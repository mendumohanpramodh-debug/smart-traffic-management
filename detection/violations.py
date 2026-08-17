
import cv2
import logging
from datetime import datetime
from .base_detector import BaseDetector

logger = logging.getLogger(__name__)

class ViolationDetector(BaseDetector):
    def __init__(self, config):
        super().__init__(config)
        self.load_model(config.get('models',{}).get('vehicle_person_model','yolov8n.pt'))
        
    def analyze_violations(self, frame, signal_state=None, stop_line_y=None, footpath_regions=None):
        red_light_violations = []
        
        # Helmet and footpath checks are explicitly out of scope for v1
        # NotImplementedError("Helmet and footpath detection not implemented in v1")
        
        if signal_state == 'RED' and stop_line_y is not None:
            objs = self.detect(frame)
            for o in objs:
                x1, y1, x2, y2 = o['bbox']
                # Check if the bounding box crosses the stop line
                if y1 < stop_line_y and y2 > stop_line_y:
                    red_light_violations.append({
                        'bbox': o['bbox'], 
                        'class_name': o['name'], 
                        'confidence': o['conf']
                    })
                    
        total = len(red_light_violations)
        return {
            'timestamp': datetime.now().isoformat(),
            'total_violations': total,
            'helmet_violations': [],
            'red_light_violations': red_light_violations,
            'footpath_violations': []
        }
        
    def draw_violations(self, frame, violations):
        try:
            for rv in violations.get('red_light_violations', []):
                x1, y1, x2, y2 = rv.get('bbox', [0,0,0,0])
                cv2.rectangle(frame, (x1, y1), (x2, y2), (0, 165, 255), 2)
                cv2.putText(frame, 'RED LIGHT VIOLATION', (x1, max(y1-6, 10)), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 165, 255), 2)
        except Exception as e:
            logger.error(f"Error drawing violations: {e}")
        return frame
