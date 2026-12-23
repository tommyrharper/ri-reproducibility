#!/bin/sh
# ssh's SSH_ASKPASS for Connect: CSD3 asks for the password, then a TOTP code.
case "$1" in
  *[Pp]assword*) cat "$RI_CSD3_SECRETS/password" ;;
  *) cat "$RI_CSD3_SECRETS/code" ;;
esac
