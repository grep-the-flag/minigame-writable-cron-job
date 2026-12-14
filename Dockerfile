FROM python:3.15-alpine@sha256:0f9552bb28711333da16915ec146f5e6bb44a7fdac9ced15dc17c2e0206346dd

# The digest says what the build starts from; the upgrade takes the fixes that exist since.
RUN apk upgrade --no-cache && apk add --no-cache openssh-server openssh-keygen shadow tini

# No installer: the game installs nothing at run time, and `pip` carries libraries of its own that
# would have to be kept free of findings. `ensurepip` holds a second copy of it.
RUN rm -rf /usr/local/bin/pip* /usr/local/lib/python3.15/site-packages/pip* \
      /usr/local/lib/python3.15/ensurepip

# No setuid or setgid program, and nowhere a player may write but where the game says so
# (`/dev/shm` and `/dev/mqueue` are mounts: the server closes them when it starts).
RUN find / -xdev -type f \( -perm -4000 -o -perm -2000 \) -exec chmod ug-s {} + \
 && chmod 0755 /tmp /var/tmp \
 && addgroup -S -g 990 gamekeys \
 && adduser -S -D -H -h / -s /sbin/nologin -u 990 -G gamekeys gamekeys \
 && addgroup -S -g 991 reaper \
 && adduser -S -D -H -h / -s /sbin/nologin -u 991 -G reaper reaper \
 && cd /usr/local/lib/python3.15 \
 && python3 -m compileall -q -l . collections ctypes email encodings html http importlib json re urllib

COPY --chmod=0644 image/sshd_config /etc/ssh/sshd_config
COPY --chmod=0600 image/crontab /etc/crontabs/root
COPY --chmod=0755 image/gamekeys.py /usr/local/bin/gamekeys
COPY --chmod=0755 image/gameshell /usr/local/libexec/game/gameshell
COPY --chmod=0644 image/maintenance.sh image/switch.py image/account.py /usr/local/libexec/game/
COPY --chmod=0644 image/__main__.py /opt/game/
COPY --chmod=0644 game/ /opt/game/game/

# The shell `gameshell` runs in, execute-only: its comment says why. Its name is how busybox knows
# what to be.
RUN install -o root -g root -m 0711 /bin/busybox /usr/local/libexec/game/sh \
 && chmod 0755 /opt/game /opt/game/game /usr/local/libexec/game

EXPOSE 22 8000
ENTRYPOINT ["/sbin/tini", "--"]
CMD ["/usr/local/bin/python3", "-I", "/opt/game"]
