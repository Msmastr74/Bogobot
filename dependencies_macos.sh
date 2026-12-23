#!/bin/bash
# For macOS using Homebrew
set -e

# Install Homebrew first if needed:
# https://brew.sh

# Update Homebrew formulae
brew update

# Install system binaries
# python: Python 3 and pip
# tesseract: OCR engine and libtesseract shared library
# ffmpeg: stream piping
# node: runs YouTube's JavaScript challenges for yt-dlp
brew install python tesseract ffmpeg node wasmtime

# Install Python libraries
# discord.py: Bot API
# openai: hosted or OpenAI-compatible AI action selection and replies
# numpy & Pillow: Image manipulation for OCR
# aiohttp: YouTube API communication (also a dependency of discord.py, just explicitly included here)
# opencv-python: image preprocessing
# yt-dlp: livestream extraction
python3 -m pip install --upgrade pip
python3 -m pip install discord.py openai numpy Pillow aiohttp 'yt-dlp[default]' opencv-python pyuca pytchat google-api-python-client google-auth google-auth-oauthlib google-auth-httplib2 pydantic python-dotenv

# Verify libtesseract can be loaded by Python's ctypes path.
python3 - <<'PY'
import ctypes
import ctypes.util

path = ctypes.util.find_library("tesseract") or "libtesseract.dylib"
ctypes.CDLL(path)
print(f"libtesseract load check passed: {path}")
PY
