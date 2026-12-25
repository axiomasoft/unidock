# The only build context is the allow-list assembled by ops/build.sh.
FROM postgres:19.0-trixie AS database
COPY pg/ /opt/fs/
USER postgres
ENTRYPOINT ["/bin/bash","/opt/fs/start.sh"]

FROM scratch AS application
# runtime/ ships /unidock, /reader-worker, /pdf-render-worker (zero GPL Poppler/fontconfig;
# static libpdfium.a staged when built with FS_PDFIUM_STATIC_LIB), and pinned *.sha manifests.
COPY runtime/ /
COPY --chown=33:33 private/ /originals/
COPY --chown=33:33 private/ /journal/
COPY --chown=33:33 shared/ /ipc/
COPY --chown=34:33 shared/ /policy/
COPY --chown=34:33 shared/ /authority/
USER 33:33
ENTRYPOINT ["/unidock"]
