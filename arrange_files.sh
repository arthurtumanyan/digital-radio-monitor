#!/bin/bash

# Define the source and destination directories
src_dir="voices"
dest_dir="voices"

# Loop through all the audio files in the source directory
for file in $src_dir/*.wav; do
  # Extract the start_time from the filename
  start_time=$(echo $file | awk -F'-' '{print $5}')

  # Convert the start_time to a human-readable date
  date=$(date -d @$start_time +%Y-%m-%d)

  # Create the destination directory if it doesn't exist
  mkdir -p $dest_dir/$date

  # Move the audio file to the appropriate destination directory
  mv $file $dest_dir/$date/
done
