if [[ -z "${HIPPO_SESSION_ID}" ]]; then
    export HIPPO_SESSION_ID="$(uuidgen)"
fi
