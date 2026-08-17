
import sys
from flask import Flask, render_template, request, jsonify, send_from_directory
from pathlib import Path
import uuid
import os

APP_ROOT = Path(__file__).resolve().parent.parent
UPLOAD = APP_ROOT / 'uploads'
UPLOAD.mkdir(parents=True, exist_ok=True)

# Ensure the project root is on sys.path so 'from main import' works
# regardless of what directory Flask is launched from.
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from main import SmartTrafficApp
# Fix #1: constructor parameter is config_file, not config_path
processor = SmartTrafficApp(config_file=str(APP_ROOT / 'config' / 'system_config.json'))
processor.latest_results = {} # ensure it exists

app = Flask(__name__, template_folder='templates', static_folder='static')

@app.route('/')
def index():
    return render_template('index.html')

import cv2
def generate_frames():
    source = processor.config.get('camera_source')
    cap = cv2.VideoCapture(str(APP_ROOT / source) if source else 0)
    while True:
        ret, frame = cap.read()
        if not ret: 
            # loop video for demo
            cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
            continue
            
        processor.frame_count += 1
        if processor.frame_count % processor.config.get('detection_interval', 1) == 0:
            processor.latest_results = processor.process_frame(frame)
            
        if processor.latest_results:
            frame = processor.draw_complete_analysis(frame, processor.latest_results)
            
        ret, buffer = cv2.imencode('.jpg', frame)
        if not ret: continue
        yield (b'--frame\r\n'
               b'Content-Type: image/jpeg\r\n\r\n' + buffer.tobytes() + b'\r\n')

@app.route('/stream')
def stream():
    from flask import Response
    return Response(generate_frames(), mimetype='multipart/x-mixed-replace; boundary=frame')

@app.route('/api/status')
def api_status():
    return jsonify({'status': 'running' if getattr(processor, 'latest_results', None) else 'idle'})

@app.route('/api/stats')
def api_stats():
    res = getattr(processor, 'latest_results', {})
    stats = getattr(processor, 'system_stats', {})
    
    # We want total vehicles in current frame, signal state, etc.
    # The dashboard needs: vehicles_total, signal, v_helmet, v_red, v_emg, densityChart
    density = res.get('density', {})
    signals = res.get('signals', {}).get('signals', {})
    # default to north signal
    signal_state = signals.get('north', {}).get('state', 'RED')
    
    return jsonify({
        'vehicles_current_frame': density.get('total_vehicles', 0),
        'vehicles_total': stats.get('total_vehicles', 0),
        'signal': signal_state,
        'lane_counts': density.get('lane_counts', {})
    })

@app.route('/api/violations')
def api_violations():
    res = getattr(processor, 'latest_results', {})
    stats = getattr(processor, 'system_stats', {})
    
    violations = res.get('violations', {})
    emergencies = res.get('emergencies', {})
    
    return jsonify({
        'helmet': len(violations.get('helmet_violations', [])),
        'red_light': len(violations.get('red_light_violations', [])),
        'emergency': 1 if emergencies.get('emergency_vehicles') else 0, # just binary for now
        'emergency_status': emergencies.get('_status', 'active'),
        'total_violations_ever': stats.get('total_violations', 0),
        'total_emergencies_ever': stats.get('emergency_events', 0)
    })

@app.route('/upload', methods=['GET', 'POST'])
def upload():
    if request.method == 'POST':
        f = request.files.get('video')
        if not f:
            return 'No file', 400
        name = str(uuid.uuid4()) + '_' + f.filename
        path = UPLOAD / name
        f.save(str(path))
        outp = APP_ROOT / 'output'
        outp.mkdir(parents=True, exist_ok=True)
        annotated = outp / ('annotated_' + name)
        # Fix #2: process_video_file() is now implemented on SmartTrafficApp
        res = processor.process_video_file(str(path), str(annotated))
        return jsonify({'status': 'done', 'result': res})
    return render_template('upload.html')

@app.route('/static/<path:p>')
def static_proxy(p):
    return send_from_directory(app.static_folder, p)

if __name__ == '__main__':
    # debug=False: never expose the Werkzeug debugger to the network
    app.run(host='0.0.0.0', port=5000, debug=False)
