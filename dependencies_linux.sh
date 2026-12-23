#!/bin/bash
set -e

# Update system repositories
sudo apt update && sudo apt upgrade -y

# Install system binaries
# python3-pip for package management
# tesseract-ocr/libtesseract-dev for libtesseract OCR
# ffmpeg for stream piping
sudo apt install python3 python3-pip tesseract-ocr libtesseract-dev ffmpeg -y

curl https://wasmtime.dev/install.sh -sSf | bash

# yt-dlp needs Node.js 22+ for YouTube's JavaScript challenges; distro packages are often older
if ! node -e 'process.exit(parseInt(process.versions.node) >= 22 ? 0 : 1)' 2>/dev/null; then
    echo "Warning: Node.js 22+ was not found. Install it from https://nodejs.org to read the livestream." >&2
fi

# Install Python libraries
# discord.py: Bot API
# openai: hosted or OpenAI-compatible AI action selection and replies
# numpy, Pillow & opencv-python: Image manipulation for OCR
# aiohttp: YouTube API communication (also a dependency of discord.py, just explicitly included here)
# yt-dlp: Livestream data extraction
python3 -m pip install --upgrade pip
python3 -m pip install discord.py openai numpy Pillow aiohttp 'yt-dlp[default]' opencv-python pyuca pytchat google-api-python-client google-auth google-auth-oauthlib google-auth-httplib2 pydantic python-dotenv

# Verify libtesseract can be loaded by Python's ctypes path.
python3 - <<'PY'
import ctypes
import ctypes.util

path = ctypes.util.find_library("tesseract") or "libtesseract.so"
ctypes.CDLL(path)
print(f"libtesseract load check passed: {path}")
PY
