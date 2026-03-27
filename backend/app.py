"""
Main Flask Application for AI-Based Adaptive Traffic Signal Control System
Handles vehicle detection using YOLOv8 and adaptive signal timing
"""

import os
from pathlib import Path

os.environ.setdefault("YOLO_CONFIG_DIR", os.path.dirname(__file__))

from flask import Flask, jsonify, request
from flask_cors import CORS
import cv2
import numpy as np
from ultralytics import YOLO
from datetime import datetime
import threading
import time
from supabase_logger import SupabaseLogger

app = Flask(__name__)
# Configure CORS to allow requests from frontend (localhost:3000)
# NOTE: origins="*" is for development only. In production, restrict to specific domains.
CORS(app, resources={r"/*": {"origins": "*"}})

# Global variables
model = None
current_lane_counts = {"North": 0, "South": 0, "East": 0, "West": 0}
signal_timings = {"North": 30, "South": 30, "East": 30, "West": 30}
current_active_lane = "North"
signal_start_time = time.time()
traffic_history = []
processing_video = False
video_path = None
current_detection_mode = "yolo"
last_history_signature = None
last_history_timestamp = 0

# Initialize Supabase logger
supabase_logger = SupabaseLogger()

# Vehicle classes from COCO dataset
VEHICLE_CLASSES = ['car', 'motorcycle', 'bus', 'truck']
LANE_REGIONS = {
    "North": (0.38, 0.0, 0.62, 0.5),
    "South": (0.38, 0.5, 0.62, 1.0),
    "East": (0.5, 0.38, 1.0, 0.62),
    "West": (0.0, 0.38, 0.5, 0.62),
}

def load_model():
    """Load YOLOv8 model"""
    global model
    try:
        # Try to load pretrained YOLOv8 model
        model_path = os.path.join(os.path.dirname(__file__), 'yolov8n.pt')
        if not os.path.exists(model_path):
            print("Downloading YOLOv8 model...")
            model = YOLO('yolov8n.pt')  # This will auto-download
        else:
            model = YOLO(model_path)
        print("YOLOv8 model loaded successfully!")
        return True
    except Exception as e:
        print(f"Error loading model: {e}")
        return False

def resolve_video_source(video_source):
    """Resolve numeric, relative, and absolute video sources."""
    if isinstance(video_source, str):
        video_source = video_source.strip()
        if not video_source:
            return 0
        if video_source.isdigit():
            return int(video_source)

        source_path = Path(video_source).expanduser()
        backend_dir = Path(__file__).resolve().parent
        candidates = [source_path]
        if not source_path.is_absolute():
            candidates.insert(0, (backend_dir / source_path).resolve())
            candidates.insert(1, (backend_dir.parent / source_path).resolve())

        for candidate in candidates:
            if candidate.exists():
                return str(candidate)

        return str(source_path)

    return video_source

def select_detection_mode(video_source):
    """Use classical CV for the bundled synthetic demo videos."""
    if isinstance(video_source, str):
        normalized_source = video_source.replace("\\", "/").lower()
        if "sample_videos" in normalized_source or "traffic_sample" in normalized_source:
            return "synthetic"
    return "yolo"

def count_synthetic_vehicles(frame):
    """Count brightly colored synthetic vehicles in the generated demo videos."""
    if frame is None or frame.size == 0:
        return 0

    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, (0, 70, 70), (179, 255, 255))

    kernel = np.ones((5, 5), np.uint8)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)

    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    return sum(1 for contour in contours if 600 <= cv2.contourArea(contour) <= 15000)

def record_history_snapshot(force=False):
    """Store recent traffic snapshots locally for the dashboard history table."""
    global last_history_signature, last_history_timestamp

    if not force and not processing_video:
        return

    signature = (
        current_active_lane,
        tuple(current_lane_counts[lane] for lane in ("North", "South", "East", "West")),
        tuple(signal_timings[lane] for lane in ("North", "South", "East", "West")),
    )
    now = time.time()

    if not force:
        if signature == last_history_signature:
            return
        if now - last_history_timestamp < 2:
            return

    traffic_history.append({
        "timestamp": datetime.now().isoformat(),
        "lane": current_active_lane,
        "vehicle_count": current_lane_counts[current_active_lane],
        "signal_time": signal_timings[current_active_lane],
        "north_count": current_lane_counts["North"],
        "south_count": current_lane_counts["South"],
        "east_count": current_lane_counts["East"],
        "west_count": current_lane_counts["West"],
    })
    if len(traffic_history) > 100:
        del traffic_history[:-100]

    last_history_signature = signature
    last_history_timestamp = now

def count_vehicles(frame):
    """Count vehicles in a frame using YOLOv8"""
    global model, current_detection_mode
    if current_detection_mode == "synthetic":
        return count_synthetic_vehicles(frame)
    if model is None:
        return count_synthetic_vehicles(frame)
    
    try:
        results = model(frame, verbose=False)
        vehicle_count = 0
        
        for result in results:
            boxes = result.boxes
            for box in boxes:
                cls = int(box.cls[0])
                class_name = model.names[cls]
                if class_name in VEHICLE_CLASSES:
                    vehicle_count += 1
        
        return vehicle_count
    except Exception as e:
        print(f"Error counting vehicles: {e}")
        return 0

def calculate_adaptive_timing(lane_counts):
    """
    Calculate adaptive signal timing based on vehicle counts
    Uses weighted distribution based on traffic density
    """
    total_vehicles = sum(lane_counts.values())
    
    if total_vehicles == 0:
        # Default timing when no vehicles
        return {lane: 30 for lane in lane_counts.keys()}
    
    # Minimum and maximum timing constraints
    MIN_TIME = 15
    MAX_TIME = 90
    TOTAL_CYCLE_TIME = 120
    
    timings = {}
    for lane, count in lane_counts.items():
        # Calculate proportional time
        if total_vehicles > 0:
            proportion = count / total_vehicles
            time_allocated = int(TOTAL_CYCLE_TIME * proportion)
        else:
            time_allocated = TOTAL_CYCLE_TIME // len(lane_counts)
        
        # Apply constraints
        time_allocated = max(MIN_TIME, min(MAX_TIME, time_allocated))
        timings[lane] = time_allocated
    
    return timings

def process_video_stream(video_source):
    """Process video stream and update vehicle counts"""
    global current_lane_counts, signal_timings, processing_video
    
    cap = cv2.VideoCapture(video_source)
    
    while processing_video and cap.isOpened():
        ret, frame = cap.read()
        if not ret:
            # Loop video
            cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
            continue
        
        height, width = frame.shape[:2]
        
        # Process each lane
        for lane, (x1, y1, x2, y2) in LANE_REGIONS.items():
            # Extract lane region
            x1_px, y1_px = int(width * x1), int(height * y1)
            x2_px, y2_px = int(width * x2), int(height * y2)
            lane_frame = frame[y1_px:y2_px, x1_px:x2_px]
            
            # Count vehicles in lane
            count = count_vehicles(lane_frame)
            current_lane_counts[lane] = count
        
        # Update signal timings
        signal_timings = calculate_adaptive_timing(current_lane_counts)
        record_history_snapshot()
        
        # Small delay to prevent excessive processing
        time.sleep(0.5)
    
    cap.release()

def signal_controller():
    """Control traffic signals based on adaptive timing"""
    global current_active_lane, signal_start_time, current_lane_counts, signal_timings
    
    lanes = ["North", "South", "East", "West"]
    lane_index = 0
    
    while True:
        current_active_lane = lanes[lane_index]
        current_time = signal_timings[current_active_lane]
        signal_start_time = time.time()
        
        # Log to Supabase
        log_data = {
            "lane": current_active_lane,
            "vehicle_count": current_lane_counts[current_active_lane],
            "signal_time": current_time,
            "all_counts": current_lane_counts.copy()
        }
        supabase_logger.log_traffic_event(log_data)
        if processing_video:
            record_history_snapshot(force=True)
        
        # Wait for signal duration
        time.sleep(current_time)
        
        # Move to next lane
        lane_index = (lane_index + 1) % len(lanes)

@app.route('/api/status', methods=['GET'])
def get_status():
    """Get current traffic status"""
    elapsed = int(time.time() - signal_start_time)
    remaining = max(0, signal_timings[current_active_lane] - elapsed)
    
    response_data = {
        "success": True,
        "data": {
            "current_lane": current_active_lane,
            "lane_counts": current_lane_counts,
            "signal_timings": signal_timings,
            "remaining_time": remaining,
            "is_processing": processing_video,
            "detection_mode": current_detection_mode,
            "video_source": video_path,
            "timestamp": datetime.now().isoformat()
        }
    }
    
    # Log API response for debugging
    print(f"[API] GET /api/status - Response: {response_data['data']['current_lane']}, Vehicle counts: {current_lane_counts}")
    
    return jsonify(response_data)

@app.route('/api/history', methods=['GET'])
def get_history():
    """Get traffic history from Supabase"""
    try:
        history = supabase_logger.get_recent_logs(limit=50)
        if not history:
            history = list(reversed(traffic_history[-50:]))
        print(f"[API] GET /api/history - Retrieved {len(history) if history else 0} records")
        return jsonify({
            "success": True,
            "data": history
        })
    except Exception as e:
        print(f"[API] GET /api/history - Error: {str(e)}")
        return jsonify({
            "success": False,
            "error": str(e)
        }), 500

@app.route('/api/start', methods=['POST'])
def start_processing():
    """Start video processing"""
    global processing_video, video_path, current_detection_mode, last_history_signature, last_history_timestamp
    
    data = request.json
    requested_source = data.get('video_path', 0)  # 0 for webcam
    video_source = resolve_video_source(requested_source)
    
    print(f"[API] POST /api/start - Request received with video_source: {requested_source}, resolved: {video_source}")
    
    if processing_video:
        print("[API] POST /api/start - Already processing, returning 400")
        return jsonify({
            "success": False,
            "message": "Already processing"
        }), 400

    test_cap = cv2.VideoCapture(video_source)
    if not test_cap.isOpened():
        test_cap.release()
        print(f"[API] POST /api/start - Failed to open video source: {video_source}")
        return jsonify({
            "success": False,
            "message": f"Unable to open video source: {requested_source}"
        }), 400
    test_cap.release()
    
    processing_video = True
    video_path = video_source
    current_detection_mode = select_detection_mode(video_source)
    last_history_signature = None
    last_history_timestamp = 0
    
    # Start video processing in background thread
    thread = threading.Thread(target=process_video_stream, args=(video_source,))
    thread.daemon = True
    thread.start()
    
    print(f"[API] POST /api/start - Processing started successfully")
    return jsonify({
        "success": True,
        "message": "Processing started"
    })

@app.route('/api/stop', methods=['POST'])
def stop_processing():
    """Stop video processing"""
    global processing_video
    if processing_video:
        record_history_snapshot(force=True)
    processing_video = False
    
    print("[API] POST /api/stop - Processing stopped")
    return jsonify({
        "success": True,
        "message": "Processing stopped"
    })

@app.route('/api/health', methods=['GET'])
def health_check():
    """Health check endpoint"""
    print("[API] GET /api/health - Health check requested")
    return jsonify({
        "status": "ok",
        "message": "Backend is running"
    })

if __name__ == '__main__':
    print("=" * 50)
    print("AI-Based Adaptive Traffic Signal Control System")
    print("=" * 50)
    
    # Load YOLOv8 model
    print("\nLoading YOLOv8 model...")
    load_model()
    
    # Start signal controller in background
    controller_thread = threading.Thread(target=signal_controller)
    controller_thread.daemon = True
    controller_thread.start()
    
    print("\n✅ Flask backend running on http://localhost:5000")
    print("\nAvailable endpoints:")
    print("  GET  /api/status   - Get current traffic status")
    print("  GET  /api/history  - Get traffic history")
    print("  POST /api/start    - Start video processing")
    print("  POST /api/stop     - Stop video processing")
    print("  GET  /api/health   - Health check")
    print("=" * 50)
    
    debug_mode = os.getenv("FLASK_DEBUG", "0") == "1"
    app.run(host='0.0.0.0', port=5000, debug=debug_mode, threaded=True, use_reloader=debug_mode)
