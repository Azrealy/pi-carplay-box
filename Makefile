.PHONY: test check build preview clean

# Fast path for app contributions. No Linux packages or hardware needed.
test:
	python3 ui/catalog.py
	python3 -m unittest discover -s tests -p 'test_apps.py' -b
	python3 -m unittest discover -s tests -p 'test_display.py' -b
	python3 -m unittest discover -s tests -p 'test_tools.py' -b
	python3 -m unittest discover -s tests -p 'test_usb_profile.py' -b

build:
	desktop/build-wlcap.sh

# Offline Debian checks. The stage directory is temporary and never activated.
check: build
	$(CC) -std=c11 -O2 -Wall -Wextra -pthread -Idesktop/build tests/test_encoder.c \
		desktop/build/*-protocol.c $$(pkg-config --cflags --libs wayland-client) -o desktop/build/test-encoder
	desktop/build/test-encoder
	python3 -m unittest discover -s tests -b
	xvfb-run -a -s '-screen 0 1620x1080x24' env GDK_BACKEND=x11 NO_AT_BRIDGE=1 python3 tests/ui_smoke.py -b
	shellcheck install.sh desktop/*.sh link/*.sh tests/*.sh
	bash tests/usb.sh
	python3 -m pyflakes link ui tests tools desktop/serve.py
	@set -eu; stage=$$(mktemp -d); trap 'rm -rf -- "$$stage"' EXIT; \
		./install.sh --stage "$$stage"; \
		test -x "$$stage/opt/pi-carplay/desktop/wlcap"; \
		test -f "$$stage/opt/pi-carplay/desktop/serve.py"; \
		test -f "$$stage/opt/pi-carplay/ui/youtube/h264.js"; \
		test -f "$$stage/opt/pi-carplay/tools/check_video.py"; \
		test ! -e "$$stage/opt/pi-carplay/tools/iphone_id.py"; \
		test -x "$$stage/opt/pi-carplay/link/run.sh"; \
		test -f "$$stage/opt/pi-carplay/link/usb_profile.py"; \
		test -f "$$stage/etc/systemd/system/pi-carplay-ui.service"; \
		test -f "$$stage/etc/systemd/system/pi-carplay-link.service"

preview:
	python3 ui/main.py --preview

clean:
	rm -rf desktop/build desktop/wlcap build/raw-gadget
