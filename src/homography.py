"""
Per-Camera Ground-Plane Homography Calibration for MotionGuard.

Projects 2D image-space bounding-box road-contact points ((x1 + x2) / 2, y2)
into real-world ground-plane coordinates (meters) using a 3x3 perspective
homography matrix per fixed CCTV camera.
"""

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

import cv2
import numpy as np


def bbox_ground_point(bbox_xyxy: Sequence[float]) -> Optional[Tuple[float, float]]:
    """Return the bottom-center road-contact point (x_center, y_bottom) of an xyxy box."""
    if not bbox_xyxy or len(bbox_xyxy) != 4:
        return None
    x1, _, x2, y2 = [float(v) for v in bbox_xyxy]
    return ((x1 + x2) / 2.0, y2)


def compute_homography(
    image_points: Sequence[Sequence[float]],
    world_points_m: Sequence[Sequence[float]],
) -> List[List[float]]:
    """
    Compute a 3x3 perspective homography matrix mapping 4+ image (x, y) pixels
    to 4+ ground-plane (X, Y) coordinates in meters.
    """
    if len(image_points) < 4 or len(world_points_m) < 4:
        raise ValueError("At least 4 corresponding point pairs are required.")
    if len(image_points) != len(world_points_m):
        raise ValueError("image_points and world_points_m must have the same length.")

    src = np.asarray(image_points, dtype=np.float32)
    dst = np.asarray(world_points_m, dtype=np.float32)

    if len(src) == 4:
        matrix = cv2.getPerspectiveTransform(src, dst)
    else:
        matrix, _ = cv2.findHomography(src, dst, method=cv2.RANSAC)

    if matrix is None:
        raise ValueError("Could not compute a valid homography matrix from the given points.")

    return [[float(val) for val in row] for row in matrix]


def project_point(
    point_xy: Sequence[float],
    homography_matrix: Sequence[Sequence[float]],
) -> Tuple[float, float]:
    """Project a single 2D image point (x, y) to ground-plane meters (X, Y)."""
    if not point_xy or len(point_xy) != 2:
        raise ValueError("point_xy must be a 2-element (x, y) sequence.")

    h = np.asarray(homography_matrix, dtype=np.float64)
    if h.shape != (3, 3):
        raise ValueError("homography_matrix must have shape (3, 3).")

    x, y = float(point_xy[0]), float(point_xy[1])
    vec = h @ np.array([x, y, 1.0], dtype=np.float64)
    if abs(vec[2]) < 1e-9:
        raise ValueError("Homography projection denominator is near zero.")

    return (float(vec[0] / vec[2]), float(vec[1] / vec[2]))


def compute_ground_distance_m(
    bbox_a: Sequence[float],
    bbox_b: Sequence[float],
    homography_matrix: Sequence[Sequence[float]],
) -> Optional[float]:
    """Compute ground-plane Euclidean distance in meters between two vehicle boxes."""
    pt_a = bbox_ground_point(bbox_a)
    pt_b = bbox_ground_point(bbox_b)
    if pt_a is None or pt_b is None:
        return None

    gx_a, gy_a = project_point(pt_a, homography_matrix)
    gx_b, gy_b = project_point(pt_b, homography_matrix)
    return float(math.hypot(gx_a - gx_b, gy_a - gy_b))


def load_camera_homography(
    camera_id: str,
    config: Optional[Dict[str, Any]] = None,
) -> Optional[List[List[float]]]:
    """
    Look up a calibrated 3x3 homography matrix for `camera_id` from config.
    Supports either `homography_matrix` directly or `src_points` + `dst_points_m`.
    Returns None if the camera has no homography configured.
    """
    if not camera_id:
        return None

    if config is None:
        from src.config import load_config
        config = load_config()

    cameras = config.get("cameras") or {}
    cam_cfg = cameras.get(camera_id)
    if not isinstance(cam_cfg, dict):
        return None

    if "homography_matrix" in cam_cfg and cam_cfg["homography_matrix"]:
        return cam_cfg["homography_matrix"]

    src_pts = cam_cfg.get("src_points")
    dst_pts = cam_cfg.get("dst_points_m")
    if src_pts and dst_pts:
        return compute_homography(src_pts, dst_pts)

    return None
