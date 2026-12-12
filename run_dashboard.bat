@echo off
cd /d %~dp0
.venv\Scripts\python.exe -m streamlit run dashboard\app.py -- --config config\config.yaml
