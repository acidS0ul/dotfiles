PM = pacman
PM_INSTALL = $(PM) -S --needed

all: packages dotfiles install aur

packages:
	xargs -a packages.txt -r $(PM_INSTALL)

# --adopt: существующие файлы в $HOME заносятся в репозиторий и
# заменяются симлинками. После — проверь git diff, при желании откати.
dotfiles:
	stow --dotfiles --adopt .

install: zed opencode

zed:
	curl -fsSL https://zed.dev/install.sh -o /tmp/zed-install.sh
	sh /tmp/zed-install.sh
	rm -f /tmp/zed-install.sh

opencode:
	curl -fsSL https://opencode.ai/v2/install -o /tmp/opencode-install.sh
	bash /tmp/opencode-install.sh
	rm -f /tmp/opencode-install.sh

singbox:
	./scripts/singbox-setup.sh

aur:
	@command -v yay >/dev/null 2>&1 || { \
		rm -rf /tmp/yay && \
		git clone https://aur.archlinux.org/yay.git /tmp/yay && \
		cd /tmp/yay && makepkg -si && \
		cd - && rm -rf /tmp/yay; \
	}

.PHONY: all packages dotfiles install zed opencode singbox aur
