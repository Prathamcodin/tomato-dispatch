# The same PostgreSQL version as the database, so that its tools always fit, with bash, curl to copy backups
# elsewhere, and pv to slow them down.
FROM postgres:16-alpine
RUN apk add --no-cache bash coreutils curl pv
COPY --chmod=755 backup.sh restore.sh /usr/local/bin/
ENTRYPOINT []
CMD ["backup.sh", "forever"]
