#!/bin/bash

# Input and output filenames
INPUT_FILE=$1
OUTPUT_FILE=$2

ffmpeg -y -i $INPUT_FILE -af "highpass=f=200, lowpass=f=3000, afftdn=nt=w:om=o" temp1.wav &> /dev/null
if [[ $? -eq 0 ]]
then
    ffmpeg -y -i temp1.wav -af "dynaudnorm" temp2.wav &> /dev/null
    if [[ $? -eq 0 ]]
    then
        # Convert the audio to MP3 format
        ffmpeg -y -i temp2.wav -vn -ar 44100 -ac 2 -ab 192k -f mp3 "$OUTPUT_FILE" &> /dev/null
        # Clean up temporary files
        rm -rf temp1.wav temp2.wav
    fi
fi
