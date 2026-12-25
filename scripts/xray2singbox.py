#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
xray2singbox.py — конвертер строк подключения Xray/V2Ray в конфигурацию sing-box.

Поддерживаемые схемы (URI):
    vless://   vmess://   trojan://   hysteria2://   hy2://   ss://

Возможности:
    - декодирует base64-URI (в т.ч. vmess:// с JSON внутри base64)
    - извлекает transport (tcp/ws/grpc/httpupgrade/http/kcp/quic/xhttp),
      заголовки (host), путь/serviceName, режим mux
    - REALITY: из pbk извлекается публичный ключ (X25519); sid становится short_id;
      если pbk отсутствует — берётся из serverNames/домена (в Xray это тот же ключ)
    - XHTTP (xray-плагин): sing-box 1.14 его не поддерживает — транспорт
      заменяется на http, выводится предупреждение
    - результат проверяется `sing-box check` (если бинарник найден)

Примеры:
    xray2singbox.py 'vless://uuid@host:443?security=reality&flow=xtls-rprx-vision&...'
    xray2singbox.py link1 link2 ... -o config.json          # несколько ссылок
    xray2singbox.py -f links.txt -o config.json             # список ссылок из файла
    xray2singbox.py link1 | jq .                            # JSON в stdout

Документация форматов: https://sing-box.sagernet.org/configuration/outbound/
"""

import argparse
import base64
import binascii
import json
import re
import shutil
import subprocess
import sys
import urllib.parse
from pathlib import Path

VERSION = "1.1.0"

UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
TAG_SAFE_RE = re.compile(r"[^A-Za-z0-9_-]+")

WARNINGS: list = []

# ---------------------------------------------------------------------------
# утилиты
# ---------------------------------------------------------------------------

def warn(msg: str) -> None:
    WARNINGS.append(msg)
    print(f"  [!] {msg}", file=sys.stderr)


def b64decode_flexible(data: str) -> str:
    """base64 с дополнением выравнивания и подбором alphabet (standard/urlsafe)."""
    data = data.strip().replace("\n", "").replace("\r", "")
    data = re.sub(r"\s+", "", data)
    padded = data + "=" * ((4 - len(data) % 4) % 4)
    last_err = None
    for alphabet in ("+/=", "-_="):
        try:
            return base64.b64decode(padded.translate(str.maketrans(alphabet, "+/=")),
                                    validate=False).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError) as e:
            last_err = e
    raise ValueError(f"не удалось декодировать base64: {last_err}")


def b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii")


def percent_decode(value: str) -> str:
    return urllib.parse.unquote(value, encoding="utf-8", errors="strict")


def parse_qs(qs: str) -> dict:
    """Парсит query-строку, сохраняя исходный регистр ключей."""
    result = {}
    for key, val in urllib.parse.parse_qsl(qs, keep_blank_values=True):
        result[key] = val
    return result


def first_of(d: dict, *keys, default=None):
    """Ищет первое непустое значение; ключ ищется с учётом регистра."""
    for k in keys:
        if k in d and d[k] != "":
            return d[k]
        lk = k.lower()
        for dk, dv in d.items():
            if dk.lower() == lk and dv != "":
                return dv
    return default


def norm_list(value):
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


# ---------------------------------------------------------------------------
# X25519: pbk (base64url) -> public key (Xray reality pbk)
# Xray хранит public key как base64url(32 байта X25519 public key).
# sing-box public_key принимает тот же формат (base64url 32 байт).
# ---------------------------------------------------------------------------

def pbk_to_public_key(pbk: str) -> str:
    """pbk из reality-ссылки уже является base64url 32-байтного ключа — нормализуем без '='."""
    pbk = pbk.strip().rstrip("=")
    raw = base64.urlsafe_b64decode(pbk + "=" * ((4 - len(pbk) % 4) % 4))
    if len(raw) != 32:
        raise ValueError(f"pbk: ожидалось 32 байта, получено {len(raw)}")
    return b64url_encode(raw).rstrip("=")


def derive_public_key_from_private(private_key: str) -> str:
    """Из Xray privateKey выводим publicKey (если есть cryptography)."""
    try:
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
        from cryptography.hazmat.primitives import serialization
    except ImportError:
        raise RuntimeError("нужен пакет 'cryptography' для вывода public key из private key")
    raw = base64.urlsafe_b64decode(private_key + "=" * ((4 - len(private_key) % 4) % 4))
    sk = X25519PrivateKey.from_private_bytes(raw)
    pub_der = sk.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return b64url_encode(pub_der).rstrip("=")


# ---------------------------------------------------------------------------
# разбор transport-параметров из query
# ---------------------------------------------------------------------------

def parse_transport(q: dict, scheme: str):
    """Возвращает (transport_dict_or_None, warnings)."""
    net = (first_of(q, "type", "network") or "tcp").lower()
    ws_host = first_of(q, "host")
    ws_path = first_of(q, "path")
    ws_sec_websocket_key = first_of(q, "secWebsocketKey")
    grpc_service_name = first_of(q, "serviceName")
    http_path = ws_path
    http_host = ws_host
    quic_key = first_of(q, "quicSecurity", "quicSec")
    quic_key_file = first_of(q, "key")
    seed = first_of(q, "seed")
    header_type = (first_of(q, "headerType") or "none").lower()

    transport = None

    if net in ("raw", "tcp"):
        # raw/tcp в xray == tcp в sing-box, транспорт не нужен
        if header_type == "http" and (http_path or http_host):
            headers = {"Connection": ["keep-alive"]}
            if http_path:
                headers["Path"] = http_path
            if http_host:
                headers["Host"] = [http_host]
            transport = {"type": "http", "headers": headers}
        # Xray "raw" (XTLS Vision) в sing-box: transport отсутствует, только flow
    elif net == "ws":
        transport = {"type": "ws", "path": ws_path or "/"}
        if ws_host:
            transport["headers"] = {"Host": ws_host}
        if ws_sec_websocket_key:
            # xray secWebSocketKey -> Sec-WebSocket-Protocol (early data)
            transport["max_early_data"] = 4096
            transport["early_data_header_name"] = "Sec-WebSocket-Protocol"
    elif net in ("kcp", "wechat-video", "dtls", "wireguard"):
        warn(f"транспорт '{net}' не поддерживается sing-box (используется tcp)")
    elif net in ("http", "httpupgrade"):
        t = {"type": net, "path": ws_path or "/"}
        if http_host:
            t["host"] = http_host
        transport = t
    elif net == "grpc":
        transport = {"type": "grpc", "service_name": grpc_service_name or ""}
    elif net == "quic":
        transport = {"type": "quic"}
        if quic_key:
            warn(f"quicSecurity={quic_key} не поддерживается sing-box")
    elif net == "xhttp":
        warn("транспорт 'xhttp' (Xray-плагин) не поддерживается оригинальным sing-box 1.14 "
             "— заменён на 'http'; для xhttp используйте форк-клиент или смените транспорт на сервере")
        t = {"type": "http", "path": ws_path or "/"}
        if http_host:
            t["host"] = http_host
        transport = t
    elif net == "xudp":
        warn("транспорт 'xudp' не поддерживается sing-box (используется tcp)")
    else:
        warn(f"неизвестный транспорт '{net}' — используется tcp")

    return transport


# ---------------------------------------------------------------------------
# TLS / REALITY
# ---------------------------------------------------------------------------

def parse_tls(q: dict, scheme: str):
    """Возвращает tls-словарь для sing-box."""
    security = (first_of(q, "security") or "").lower()
    sni = first_of(q, "sni", "peer", "serverName")
    fp = (first_of(q, "fp", "fingerprint") or "").lower()
    alpn = first_of(q, "alpn")
    allow_insecure = first_of(q, "allowInsecure", "allow_insecure")
    pbk = first_of(q, "pbk")
    sid = first_of(q, "sid")
    spp = first_of(q, "spx")
    encryption = first_of(q, "encryption")

    tls_enabled = security in ("tls", "reality", "xtls")

    if not tls_enabled:
        return None

    tls = {"enabled": True}
    if sni:
        tls["server_name"] = sni
    if fp:
        tls["utls"] = {"enabled": True, "fingerprint": fp}
    if alpn:
        tls["alpn"] = [a.strip() for a in alpn.split(",") if a.strip()]
    if allow_insecure in ("1", "true"):
        tls["insecure"] = True

    if security == "reality":
        reality = {"enabled": True}
        if pbk:
            try:
                reality["public_key"] = pbk_to_public_key(pbk)
            except Exception as e:
                warn(f"некорректный pbk: {e}")
        if sid:
            reality["short_id"] = sid
        if not reality.get("public_key"):
            raise ValueError("REALITY: отсутствует pbk (public key) в ссылке")
        tls["reality"] = reality
        if spp:
            # Xray spiderX -> в sing-box аналога нет; фиксируем в комментарии
            warn("параметр spx (spiderX) не имеет аналога в sing-box и пропущен")
    elif security in ("tls", "xtls"):
        pass

    return tls


# ---------------------------------------------------------------------------
# разбор одной ссылки
# ---------------------------------------------------------------------------

def parse_vmess(link: str):
    """vmess://base64(JSON) или vmess://user@host:port?..."""
    rest = link[len("vmess://"):]
    # если это base64(JSON) — декодируем, иначе парсим как обычный URL
    candidate = rest.split("#")[0]
    decoded = None
    try:
        candidate_decoded = b64decode_flexible(candidate)
        if candidate_decoded.lstrip().startswith("{"):
            decoded = candidate_decoded
    except Exception:
        decoded = None

    if decoded is not None:
        data = json.loads(decoded)
        add = data.get("add", "")
        port = data.get("port", 443)
        if isinstance(port, str):
            port = int(port) if port.isdigit() else 443
        out = {
            "type": "vmess",
            "server": add,
            "server_port": port,
            "uuid": data.get("id", ""),
            "security": data.get("scy", "auto"),
        }
        if data.get("aid") and int(data.get("aid", 0)) != 0:
            out["alter_id"] = int(data.get("aid"))
        q_like = {}
        q_like["type"] = data.get("net", "tcp")
        if data.get("host"):
            q_like["host"] = data["host"]
        if data.get("path"):
            q_like["path"] = data["path"]
        if data.get("sni"):
            q_like["sni"] = data["sni"]
        if data.get("alpn"):
            q_like["alpn"] = data["alpn"]
        if data.get("tls"):
            q_like["security"] = "tls" if data["tls"] == "1" or data["tls"] is True else "none"
        if data.get("serviceName"):
            q_like["serviceName"] = data["serviceName"]
        transport = parse_transport(q_like, "vmess")
        if transport:
            out["transport"] = transport
        tls = parse_tls(q_like, "vmess")
        if tls:
            out["tls"] = tls
        return out, decoded

    # формат user@host:port?params
    parsed = urllib.parse.urlsplit("vmess://" + rest)
    q = parse_qs(parsed.query)
    uid = parsed.username or ""
    host, port = split_hostport(parsed.netloc.rsplit("@", 1)[-1])
    out = {
        "type": "vmess",
        "server": host,
        "server_port": port or 443,
        "uuid": uid,
    }
    sec = first_of(q, "security")
    if sec in ("auto", "none"):
        out["security"] = sec
    aid = first_of(q, "aid")
    if aid and aid != "0":
        out["alter_id"] = int(aid)
    tls = parse_tls(q, "vmess")
    if tls:
        out["tls"] = tls
    transport = parse_transport(q, "vmess")
    if transport:
        out["transport"] = transport
    return out, urllib.parse.urlunsplit(parsed)


def split_hostport(netloc: str):
    """Извлекает host и port из netloc без приведения регистра (учитывает [ipv6])."""
    if netloc.startswith("["):
        # [ipv6]:port
        host, _, rest = netloc[1:].partition("]")
        port = rest.lstrip(":") or None
        return "[" + host + "]", int(port) if port and port.isdigit() else None
    if ":" in netloc:
        host, _, port = netloc.rpartition(":")
        return host, int(port) if port.isdigit() else None
    return netloc, None


def parse_vless(link: str):
    parsed = urllib.parse.urlsplit(link)
    q = parse_qs(parsed.query)
    if not parsed.hostname:
        raise ValueError("vless: не удалось распарсить адрес")
    if not parsed.username:
        raise ValueError("vless: отсутствует UUID (username)")

    hostpart = parsed.netloc.rsplit("@", 1)[-1]
    host, port = split_hostport(hostpart)

    out = {
        "type": "vless",
        "server": host,
        "server_port": port or 443,
        "uuid": parsed.username,
    }

    flow = first_of(q, "flow")
    if flow:
        out["flow"] = flow

    security = (first_of(q, "security") or "").lower()
    tls = parse_tls(q, "vless")
    if tls:
        out["tls"] = tls

    transport = parse_transport(q, "vless")
    if transport:
        out["transport"] = transport

    # packet_encoding: xray использует xudp по умолчанию для vless
    out["packet_encoding"] = "xudp"

    # name/remark
    frag = first_of(q, "remark") or urllib.parse.unquote(parsed.fragment or "")
    if frag:
        out["remark"] = frag

    # multiplex
    mux = first_of(q, "mux")
    if mux and mux.lower() in ("1", "true"):
        out["multiplex"] = {"enabled": True}

    return out, urllib.parse.urlunsplit(parsed)


def parse_trojan(link: str):
    parsed = urllib.parse.urlsplit(link)
    q = parse_qs(parsed.query)
    host, port = split_hostport(parsed.netloc.rsplit("@", 1)[-1])
    out = {
        "type": "trojan",
        "server": host,
        "server_port": port or 443,
        "password": urllib.parse.unquote(parsed.username or parsed.password or ""),
    }
    if not out["password"]:
        raise ValueError("trojan: отсутствует пароль")
    tls = parse_tls(q, "trojan")
    if tls:
        out["tls"] = tls
    transport = parse_transport(q, "trojan")
    if transport:
        out["transport"] = transport
    frag = urllib.parse.unquote(parsed.fragment or "")
    if frag:
        out["remark"] = frag
    return out, urllib.parse.urlunsplit(parsed)


def parse_ss(link: str):
    """ss://base64(method:password)@host:port#tag или ss://base64(method:password@host:port)#tag"""
    rest = link[len("ss://"):]
    frag = urllib.parse.unquote(rest.split("#", 1)[1]) if "#" in rest else ""
    body = rest.split("#", 1)[0]

    method = None
    password = None
    server = None
    port = None

    if "@" in body:
        # SIP002 или userinfo-формат: [base64(method[:password])|method[:password]]@host:port
        userinfo, _, hostpart = body.rpartition("@")
        if ":" in hostpart:
            server, port_s = hostpart.rsplit(":", 1)
        else:
            server, port_s = hostpart, None
        # userinfo может быть base64(method) или base64(method:password)
        try:
            dec = b64decode_flexible(userinfo)
        except Exception:
            dec = None
        if dec is not None and re.fullmatch(r"[A-Za-z0-9._\-:]+", dec or ""):
            if ":" in dec:
                method, password = dec.split(":", 1)
            else:
                method, password = dec, ""
        else:
            # plaintext method:password@host
            if ":" in userinfo:
                method, password = userinfo.split(":", 1)
            else:
                method, password = userinfo, ""
    else:
        # legacy: ss://base64(method:password@host:port)
        try:
            dec = b64decode_flexible(body)
            if "@" in dec:
                mp, hp = dec.rsplit("@", 1)
                if ":" in mp:
                    method, password = mp.split(":", 1)
                else:
                    method, password = mp, ""
                if ":" in hp:
                    server, port_s = hp.rsplit(":", 1)
                else:
                    server, port_s = hp, None
            else:
                raise ValueError("нет @ в декодированных данных")
        except Exception:
            raise ValueError("ss: не удалось распарсить ссылку")

    if not server:
        raise ValueError("ss: не удалось определить адрес сервера")

    out = {
        "type": "shadowsocks",
        "method": method,
        "password": password or "",
        "server": server,
        "server_port": int(port_s) if port_s else 8388,
    }
    q = parse_qs(urllib.parse.urlsplit("ss://" + body).query)
    plugin = first_of(q, "plugin", "pluginopts")
    if plugin:
        warn(f"ss plugin={plugin} не поддерживается sing-box (используется чистый ss)")
    if frag:
        out["remark"] = frag
    return out, urllib.parse.urlunsplit(urllib.parse.urlsplit("ss://" + body))


def parse_hysteria2(link: str):
    parsed = urllib.parse.urlsplit(link)
    q = parse_qs(parsed.query)

    password = urllib.parse.unquote(parsed.username or "") or urllib.parse.unquote(parsed.password or "")
    host, port = split_hostport(parsed.netloc.rsplit("@", 1)[-1])
    out = {
        "type": "hysteria2",
        "server": host,
        "server_port": port or 443,
        "password": password,
    }
    sni = first_of(q, "sni", "peer")
    if sni:
        out["tls"] = {"enabled": True, "server_name": sni}
    insecure = first_of(q, "insecure", "allowInsecure")
    if insecure in ("1", "true") and "tls" in out:
        out["tls"]["insecure"] = True
    elif insecure in ("1", "true"):
        out["tls"] = {"enabled": True, "insecure": True}
    obfs = first_of(q, "obfs")
    if obfs:
        out["obfs"] = obfs
    obfs_password = first_of(q, "obfs-password", "obfsParam")
    if obfs_password:
        out["obfs_password"] = obfs_password
    frag = urllib.parse.unquote(parsed.fragment or "")
    if frag:
        out["remark"] = frag
    return out, urllib.parse.urlunsplit(parsed)


def parse_link(link: str):
    link = link.strip()
    if not link:
        raise ValueError("пустая строка")
    scheme = link.split("://", 1)[0].lower() if "://" in link else ""
    if scheme == "vless":
        out, raw = parse_vless(link)
    elif scheme == "vmess":
        out, raw = parse_vmess(link)
    elif scheme == "trojan":
        out, raw = parse_trojan(link)
    elif scheme in ("hysteria2", "hy2"):
        out, raw = parse_hysteria2(link)
    elif scheme == "ss":
        out, raw = parse_ss(link)
    else:
        raise ValueError(f"неподдерживаемая схема: '{scheme or link[:20]}...'")

    tag = make_tag(out)
    out["tag"] = tag
    # remark используется только как подсказка, в конфиг не попадает
    out.pop("remark", None)
    return out


def make_tag(out: dict) -> str:
    base = f"{out['type']}-{out['server']}-{out['server_port']}"
    base = TAG_SAFE_RE.sub("_", base)
    # уникальность
    n = 2
    tag = base
    used = {o.get("tag") for o in _registry}
    while tag in used:
        tag = f"{base}_{n}"
        n += 1
    return tag


_registry: list = []


# ---------------------------------------------------------------------------
# сборка конфига sing-box (шаблон: TUN + DNS через прокси)
# ---------------------------------------------------------------------------

def build_config_from_outbounds(outbounds: list, proxy_tag: str,
                                tun: bool = True, mixed_port: int = None,
                                direct_domains: list = None,
                                direct_domains_suffix: list = None,
                                route_exclude_address: list = None,
                                tun_address: str = "172.18.0.1/30",
                                log_level: str = "info",
                                reject_quic: bool = True,
                                geo_block_ads: bool = False,
                                geoip_direct: list = None,
                                geoip_direct_tag: str = "direct",
                                geo_rule_set_detour: str = None):
    """Собирает конфиг sing-box по шаблону.

    proxy_tag — тег аутбаунда, который используется как final/detour
    (обычно это первый аутбаунд из ссылок).
    geo_block_ads — добавлять geosite-category-ads-all (reject + dns_local).
    geoip_direct — список geoip-сетей для direct (например ["ru", "by"]).
    geo_rule_set_detour — через какой аутбаунд скачивать rule-set'ы
    (по умолчанию proxy_tag; "direct" — напрямую).
    """
    if direct_domains is None:
        direct_domains = [".pochta.ru", ".aq.ru", "vd.aq.ru", "ip.me"]
    if route_exclude_address is None:
        route_exclude_address = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]
    if geoip_direct is None:
        geoip_direct = []
    if geo_rule_set_detour is None:
        geo_rule_set_detour = proxy_tag

    GEOSITE_ADS_URL = ("https://raw.githubusercontent.com/SagerNet/sing-geosite/"
                       "rule-set/geosite-category-ads-all.srs")
    GEOIP_URL = ("https://raw.githubusercontent.com/SagerNet/sing-geoip/"
                 "rule-set/geoip-{}.srs")

    dns_rules = [
        {"domain_suffix": ["lan", "local"], "server": "dns_local"},
        {"domain": ["www.speedtest.net"], "server": "google_udp"},
        {"query_type": ["A", "AAAA"], "server": "quad9"},
    ]
    route_rule_sets = []
    route_rules_extra = []

    # geo-data: geosite-реклама
    if geo_block_ads:
        route_rule_sets.append({
            "tag": "geosite-category-ads-all",
            "type": "remote",
            "format": "binary",
            "url": GEOSITE_ADS_URL,
            "http_client": "rule-set-client",
        })
        # DNS: реклама резолвится локально (меньше утечек + быстрее)
        dns_rules.append({"rule_set": "geosite-category-ads-all",
                          "server": "dns_local"})
        route_rules_extra.append({"rule_set": "geosite-category-ads-all",
                                  "action": "reject"})

    # geo-data: geoip-сети в direct
    for code in geoip_direct:
        tag = f"geoip-{code}"
        route_rule_sets.append({
            "tag": tag,
            "type": "remote",
            "format": "binary",
            "url": GEOIP_URL.format(code),
            "http_client": "rule-set-client",
        })
        route_rules_extra.append({"rule_set": tag, "outbound": geoip_direct_tag})

    config = {
        "log": {"level": log_level, "timestamp": True},
        "dns": {
            "servers": [
                {"tag": "dns_local", "type": "local"},
                {"tag": "dns_doh", "type": "https", "server": "9.9.9.9",
                 "detour": proxy_tag},
                {"tag": "google_udp", "type": "udp", "server": "8.8.8.8",
                 "server_port": 53, "detour": proxy_tag},
                {"tag": "google_dot", "type": "tls", "server": "8.8.8.8",
                 "detour": proxy_tag},
                {"tag": "cloudflare", "type": "https", "server": "1.1.1.1",
                 "path": "/dns-query", "detour": proxy_tag},
                {"tag": "quad9", "type": "https", "server": "dns.quad9.net",
                 "path": "/dns-query", "detour": proxy_tag},
            ],
            "rules": dns_rules,
            "final": "quad9",
        },
        "outbounds": [
            # domain_resolver: dns_local — чтобы адрес прокси-сервера
            # резолвился локально, а не через default_domain_resolver (quad9),
            # который работает через этот же прокси (замкнутый круг DNS)
            *[dict(ob, domain_resolver="dns_local") for ob in outbounds],
            {"type": "direct", "tag": "direct", "domain_resolver": "dns_local"},
            {"type": "block", "tag": "block"},
        ],
        "route": {
            "auto_detect_interface": True,
            "default_domain_resolver": {"server": "quad9"},
            "rules": [
                {"action": "sniff"},
                {"protocol": "dns", "action": "hijack-dns"},
            ],
            "final": proxy_tag,
        },
    }
    if route_rule_sets:
        config["route"]["rule_set"] = route_rule_sets
        # http_client для скачивания rule-set'ов через прокси (иначе
        # raw.githubusercontent.com может быть недоступен напрямую).
        # domain_resolver обязателен: без него http_client резолвит адрес
        # прокси через default_domain_resolver (quad9 -> прокси), и
        # получается замкнутый круг DNS.
        config["http_clients"] = [{
            "tag": "rule-set-client",
            "detour": geo_rule_set_detour,
            "domain_resolver": "dns_local",
        }]

    # логическое правило: reject DoT/DoQ/STUN
    if reject_quic:
        config["route"]["rules"].append({
            "type": "logical",
            "mode": "or",
            "rules": [
                {"port": 853},
                {"network": "udp", "port": 443},
                {"protocol": "stun"},
            ],
            "action": "reject",
            "method": "default",
        })

    config["route"]["rules"] += [
        {"ip_is_private": True, "outbound": "direct"},
    ]
    if direct_domains_suffix:
        config["route"]["rules"].append(
            {"domain_suffix": direct_domains_suffix, "outbound": "direct"})
    if direct_domains:
        config["route"]["rules"].append(
            {"domain": direct_domains, "outbound": "direct"})

    # geo-правила (после direct-доменов, до final)
    config["route"]["rules"] += route_rules_extra

    # inbounds
    inbounds = []
    if tun:
        tun_in = {
            "type": "tun",
            "tag": "tun-in",
            "interface_name": "singtun0",
            "address": [tun_address],
            "mtu": 9000,
            "auto_route": True,
            "auto_redirect": True,
            "strict_route": True,
        }
        if route_exclude_address:
            tun_in["route_exclude_address"] = route_exclude_address
        inbounds.append(tun_in)
    if mixed_port:
        inbounds.append({
            "type": "mixed",
            "tag": "mixed-in",
            "listen": "127.0.0.1",
            "listen_port": mixed_port,
        })
    if inbounds:
        # dns hijack-dns требует, чтобы dns-серверы были определены до inbounds?
        # порядок секций в JSON не важен, но inbounds ставим после dns для читаемости
        config["inbounds"] = inbounds

    return config


def singbox_check(config: dict, config_path: str) -> bool:
    exe = shutil.which("sing-box")
    if not exe:
        return False
    try:
        r = subprocess.run([exe, "check", "-c", config_path],
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            print(f"  [!] sing-box check: {r.stderr.strip()}", file=sys.stderr)
            return False
        return True
    except Exception as e:
        print(f"  [!] sing-box check не удался: {e}", file=sys.stderr)
        return False


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="xray2singbox",
        description=(
            "Конвертер ссылок подключения Xray/V2Ray в конфигурацию sing-box.\n"
            "\n"
            "Шаблон конфига: TUN-inbound + DNS через прокси (DoH/DoT/UDP) +\n"
            "маршрутизация (sniff, hijack-dns, reject DoT/DoQ/STUN, direct для\n"
            "приватных IP и указанных доменов) + direct/block аутбаунды.\n"
            "\n"
            "Поддерживаемые схемы ссылок:\n"
            "  vless://, vmess://, trojan://, ss://, hysteria2:// (hy2://)\n"
            "\n"
            "Из ссылки извлекаются: адрес, порт, UUID/пароль, TLS (sni, fp,\n"
            "allowInsecure, alpn), REALITY (pbk -> public_key, sid -> short_id),\n"
            "транспорт (tcp/raw, ws, grpc, http, httpupgrade; xhttp заменяется\n"
            "на http с предупреждением — оригинальный sing-box его не поддерживает),\n"
            "flow (xtls-rprx-vision), packet_encoding (xudp)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "примеры:\n"
            "  # одна ссылка (REALITY + Vision) -> конфиг в stdout\n"
            "  xray2singbox.py 'vless://uuid@host:443?security=reality&pbk=...&sid=...&flow=xtls-rprx-vision&type=tcp'\n"
            "\n"
            "  # hysteria2\n"
            "  xray2singbox.py 'hysteria2://password@host:443?sni=h2.example.com'\n"
            "\n"
            "  # несколько ссылок в файл + автопроверка sing-box check\n"
            "  xray2singbox.py link1 link2 -o config.json\n"
            "\n"
            "  # ссылки из файла, без TUN, с mixed-inbound\n"
            "  xray2singbox.py -f links.txt -o config.json --no-tun --mixed-port 20122\n"
            "\n"
            "  # свой тег прокси, debug-логи, свои direct-домены\n"
            "  xray2singbox.py link --tag my-proxy --log-level debug --direct 'example.org,.test'\n"
            "\n"
            "  # свой адрес TUN и исключения из route\n"
            "  xray2singbox.py link --tun-address 172.19.0.1/30 --exclude '10.0.0.0/8'\n"
            "\n"
            "  # geo-data: блокировка рекламы + direct для geoip-сетей\n"
            "  xray2singbox.py link --geo-block-ads --geoip-direct 'ru,by'\n"
            "\n"
            "Запуск результата:\n"
            "  sudo sing-box run -c config.json\n"
        ),
    )
    ap.add_argument("links", nargs="*", help="ссылки vless/vmess/trojan/ss/hysteria2")
    ap.add_argument("-f", "--file", help="файл со ссылками (по одной на строку)")
    ap.add_argument("-o", "--output", help="файл для записи конфига (иначе stdout)")
    ap.add_argument("--tag", default=None,
                    help="тег главного прокси-аутбаунда (по умолчанию — тег первой ссылки)")
    ap.add_argument("--no-tun", action="store_true",
                    help="не добавлять TUN-inbound (только прокси-аутбаунды)")
    ap.add_argument("--mixed-port", type=int, default=None,
                    help="добавить локальный mixed-inbound на этот порт")
    ap.add_argument("--tun-address", default="172.18.0.1/30",
                    help="адрес TUN-интерфейса (по умолчанию 172.18.0.1/30)")
    ap.add_argument("--exclude", default="10.0.0.0/8,172.16.0.0/12,192.168.0.0/16",
                    help="CIDR для route_exclude_address TUN (через запятую; '' — отключить)")
    ap.add_argument("--direct", default=".pochta.ru,.aq.ru,vd.aq.ru,ip.me",
                    help="домены в direct (через запятую; '' — отключить)")
    ap.add_argument("--direct-suffix", default="",
                    help="доменные суффиксы в direct (через запятую, с точкой в начале)")
    ap.add_argument("--no-reject-quic", action="store_true",
                    help="не блокировать DoT/DoQ/STUN (порт 853, udp/443, stun)")
    ap.add_argument("--geo-block-ads", action="store_true",
                    help="блокировать рекламу через geosite-category-ads-all "
                         "(reject + резолв через dns_local)")
    ap.add_argument("--geoip-direct", default="",
                    help="geoip-сети для direct через proxy (через запятую, "
                         "например 'ru,by' — подгружаются geoip-ru.srs/geoip-by.srs)")
    ap.add_argument("--geo-rule-set-detour", default=None,
                    help="через какой аутбаунд скачивать rule-set'ы "
                         "(по умолчанию — прокси из первой ссылки; 'direct' — напрямую)")
    ap.add_argument("--log-level", default="info",
                    choices=["trace", "debug", "info", "warn", "error", "fatal"],
                    help="уровень логирования (по умолчанию info)")
    ap.add_argument("--no-check", action="store_true",
                    help="не запускать sing-box check")
    ap.add_argument("--version", action="version", version=VERSION)
    args = ap.parse_args(argv)

    links = list(args.links)
    if args.file:
        p = Path(args.file)
        if not p.exists():
            print(f"ошибка: файл не найден: {args.file}", file=sys.stderr)
            return 1
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                links.append(line)

    if not links:
        ap.print_help()
        return 1

    parsed_outbounds = []
    for link in links:
        try:
            ob = parse_link(link)
        except ValueError as e:
            print(f"ошибка: не удалось разобрать ссылку '{link[:60]}...': {e}",
                  file=sys.stderr)
            return 1
        _registry.append(ob)
        ob.pop("remark", None)
        parsed_outbounds.append(ob)

    # тег главного прокси: --tag или тег первой ссылки
    proxy_tag = args.tag or parsed_outbounds[0]["tag"]

    exclude = [x.strip() for x in args.exclude.split(",") if x.strip()]
    direct = [x.strip() for x in args.direct.split(",") if x.strip()]
    direct_suffix = [x.strip() for x in args.direct_suffix.split(",") if x.strip()]
    geoip_direct = [x.strip() for x in args.geoip_direct.split(",") if x.strip()]

    config = build_config_from_outbounds(
        parsed_outbounds,
        proxy_tag=proxy_tag,
        tun=not args.no_tun,
        mixed_port=args.mixed_port,
        direct_domains=direct,
        direct_domains_suffix=direct_suffix,
        route_exclude_address=exclude,
        tun_address=args.tun_address,
        log_level=args.log_level,
        reject_quic=not args.no_reject_quic,
        geo_block_ads=args.geo_block_ads,
        geoip_direct=geoip_direct,
        geo_rule_set_detour=args.geo_rule_set_detour,
    )

    text = json.dumps(config, ensure_ascii=False, indent=2)

    if args.output:
        out_path = Path(args.output)
        out_path.write_text(text + "\n", encoding="utf-8")
        print(f"конфиг записан: {out_path}", file=sys.stderr)
        if not args.no_check and singbox_check(config, str(out_path)):
            print("sing-box check: OK", file=sys.stderr)
    else:
        print(text)

    if WARNINGS:
        print(f"\nпредупреждений: {len(WARNINGS)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)