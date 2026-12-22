#!/bin/sh
# ssh's SSH_ASKPASS for Connect: CSD3 asks for the password, then a TOTP code.
case "$1" in
  *[Pp]assword*) printf '%s\n' "$RI_CSD3_PASSWORD" ;;
  *) printf '%s\n' "$RI_CSD3_CODE" ;;
esac
