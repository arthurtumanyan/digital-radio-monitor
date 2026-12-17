#!/bin/bash
:
set -xe
    directory=$1
    if [[ ! -d  $directory ]]
    then
        echo "No directory given"
        exit 1
    fi

    find "$directory" -type f -name "*.wav" | while read file; do
            if [[ -f $file ]]
            then
            filename="${file%.*}"
            echo "Converting mouse to bat: $filename.wav -> $filename.mp3"
            ffmpeg -nostdin -i $filename.wav -codec:a libmp3lame -q:a 4 -b:a 128k $filename.mp3 && rm $filename.wav &> /dev/null
        fi
    done