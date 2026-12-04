# Running on Windows

The full setup, configuration and deployment guide is in
[`README.md`](README.md). The short version:

1. Install Python 3.11 or 3.12 from python.org (tick "Add python.exe to PATH").
2. Open PowerShell in this folder and run:

   ```powershell
   .\run.ps1
   ```

   or double-click / run `run.bat` in Command Prompt.

   The script creates `.venv`, installs CPU dependencies, downloads and verifies
   the detector weights, copies `.env.example` to `.env` if needed, and starts
   the dashboard.

3. Open <http://127.0.0.1:5000>. If you left `TRAFFIC_ADMIN_PASSWORD` empty, the
   one-time admin password is printed in the PowerShell window.

For a server deployment use the Docker instructions in
[`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md); run `main.py` only if you want the
standalone OpenCV viewer window instead of the dashboard.
