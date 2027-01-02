FROM python:3.13-slim
WORKDIR /app
RUN pip install --no-cache-dir fastapi uvicorn websockets pydantic
COPY bridge.py /app/bridge.py
COPY light_control.py /app/light_control.py
COPY matter_diagnostics.py /app/matter_diagnostics.py
COPY switch_control.py /app/switch_control.py
COPY vacuum_control.py /app/vacuum_control.py
COPY automations_read.py /app/automations_read.py
COPY media_players_read.py /app/media_players_read.py
COPY media_player_control.py /app/media_player_control.py
EXPOSE 8765
CMD ["python", "-m", "uvicorn", "bridge:app", "--host", "0.0.0.0", "--port", "8765"]
