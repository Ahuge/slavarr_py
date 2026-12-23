# Small jobs that run on the NAS: see crontab. Built on the NAS by install.sh.
FROM docker:cli
RUN apk add --no-cache curl jq sqlite tzdata
COPY *.sh /jobs/
COPY crontab /etc/crontabs/root
RUN chmod +x /jobs/*.sh
ENTRYPOINT []
CMD ["crond", "-f", "-l", "8"]
