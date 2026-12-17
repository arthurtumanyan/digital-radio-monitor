#!/bin/bash

# Path to directory containing WAV files
DIRECTORY_PATH="voices"

# Loop over WAV files in directory
for file in "$DIRECTORY_PATH"/*.wav; do
    # Get the filename without extension
    filename=$(basename "$file" .wav)

    # Normalize the audio and save as MP3
    ./normalize.sh "$file" "$DIRECTORY_PATH/$filename.mp3"
done
