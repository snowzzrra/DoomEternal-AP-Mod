#!/bin/bash
GAME_CMD=()

for arg in "$@"; do
    # the prepared AP session keeps wineserver alive before the game starts
    if [[ "$arg" == "waitforexitandrun" || "$arg" == "--verb=waitforexitandrun" ]]; then
        arg="${arg/waitforexitandrun/run}"
    fi
    GAME_CMD+=("$arg")
done

# the launcher session starts ap_client.exe once the game process exists
exec "${GAME_CMD[@]}"
