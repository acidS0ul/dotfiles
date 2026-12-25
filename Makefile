PM_INSTALL=pacman -S --needed

all: packages dotfiles install aur

packages:
	$(PM_INSTALL) - < packages.txt

dotfiles:
	stow --dotfiles .

install: zed opencode

zed:
	curl -f https://zed.dev/install.sh | sh

opencode:
	curl -fsSL https://opencode.ai/v2/install | bash

singbox:
	./scripts/singbox-setup.sh

aur:
	git clone https://aur.archlinux.org/yay.git /tmp/yay
	cd /tmp/yay && makepkg -si
