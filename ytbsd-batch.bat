@echo off
uv run --no-project --python 3.12 --with faster-whisper==1.2.1 --with av==18.1.1 --with youtube-transcript-api==1.2.4 --with websocket-client==1.9.2 python -X utf8 "%~dp0ytbsd.py" batch %*
exit /b %errorlevel%
