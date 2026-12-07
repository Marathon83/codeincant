# zsh has no official Docker image, so the sandbox uses this one, built on the
# server as codeincant-zsh:latest by server-update.sh / setup.sh.
FROM alpine:latest
RUN apk add --no-cache zsh
