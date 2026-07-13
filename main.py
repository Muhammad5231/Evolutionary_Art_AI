# ============================================================
# CONFIGURATION
# ============================================================

CONFIG = {
    "APP_NAME": "EvolutionArt AI",
    "VERSION": "0.2.0",
    "CANVAS_WIDTH": 1024,
    "CANVAS_HEIGHT": 1024,
    "DATABASE_NAME": "EvolutionArtAI",
    "COLLECTION_NAME": "artworks",
    "API_PORT": 8000,
    "THEME": "darkly",
    "IMAGE_FOLDER": "images/generated",
    "GENERATOR_VERSION": "2.0.0",
    "LOG_FOLDER": "logs",
    "MONGO_URI": "mongodb://localhost:27017",
}

# ============================================================
# IMPORTS
# ============================================================

import os
import sys
import json
import random
import logging
import asyncio
import threading
import uuid
import time
import math
import traceback
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional, Dict, Any, List, Tuple

from PIL import Image, ImageDraw, ImageFilter, ImageStat
import numpy as np

import tkinter as tk
from tkinter import messagebox, filedialog
import ttkbootstrap as ttk
from ttkbootstrap.constants import *
from tkinter.scrolledtext import ScrolledText

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse

import motor.motor_asyncio

import requests

# ============================================================
# GLOBAL VARIABLES
# ============================================================

mongo_client: Optional[motor.motor_asyncio.AsyncIOMotorClient] = None
db = None
artworks_collection = None

current_image: Optional[Image.Image] = None
current_uuid: Optional[str] = None
current_filepath: Optional[str] = None
generated_count: int = 0

fastapi_app: Optional[FastAPI] = None
api_server_thread: Optional[threading.Thread] = None

# ============================================================
# UTILITY: SAFE STRING CONVERSION
# ============================================================

def safe_str(obj) -> str:
    """Convert any object to a string safely."""
    try:
        s = str(obj)
        if not isinstance(s, str):
            s = repr(obj)
        return s
    except Exception:
        return repr(obj)

# ============================================================
# LOGGING
# ============================================================

def setup_logging():
    log_dir = Path(CONFIG["LOG_FOLDER"])
    log_dir.mkdir(exist_ok=True)
    log_file = log_dir / f"{CONFIG['APP_NAME'].replace(' ', '_')}.log"

    logger = logging.getLogger()
    logger.setLevel(logging.DEBUG)

    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    file_formatter = logging.Formatter(
        "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    )
    fh.setFormatter(file_formatter)

    ch = logging.StreamHandler()
    ch.setLevel(logging.INFO)
    console_formatter = logging.Formatter("%(levelname)s: %(message)s")
    ch.setFormatter(console_formatter)

    logger.addHandler(fh)
    logger.addHandler(ch)

    logging.info("Logging initialized.")

# ============================================================
# DATABASE
# ============================================================

async def init_database():
    global mongo_client, db, artworks_collection
    logging.info("Connecting to MongoDB...")
    try:
        mongo_client = motor.motor_asyncio.AsyncIOMotorClient(CONFIG["MONGO_URI"])
        await mongo_client.admin.command("ping")
        db = mongo_client[CONFIG["DATABASE_NAME"]]
        artworks_collection = db[CONFIG["COLLECTION_NAME"]]
        logging.info("MongoDB connection established.")
        return True
    except Exception as e:
        logging.error(f"Failed to connect to MongoDB: {safe_str(e)}")
        return False

async def close_database():
    global mongo_client
    if mongo_client:
        mongo_client.close()
        logging.info("MongoDB connection closed.")

async def insert_artwork(artwork_doc: Dict[str, Any]) -> str:
    if artworks_collection is None:
        raise Exception("Database not connected.")
    result = await artworks_collection.insert_one(artwork_doc)
    logging.info(f"Artwork inserted with _id: {result.inserted_id}")
    return str(result.inserted_id)

# ============================================================
# IMAGE ANALYSIS (for scoring)
# ============================================================

def compute_entropy(img: Image.Image) -> float:
    """Shannon entropy of the grayscale image."""
    gray = img.convert("L")
    arr = np.array(gray).flatten()
    hist, _ = np.histogram(arr, bins=256, range=(0, 256))
    hist = hist / hist.sum() + 1e-12
    entropy = -np.sum(hist * np.log2(hist))
    max_entropy = np.log2(256)
    return entropy / max_entropy  # normalised 0-1

def compute_edge_density(img: Image.Image) -> float:
    """Edge density using simple gradient magnitude."""
    gray = np.array(img.convert("L")).astype(np.float32)
    gx = np.diff(gray, axis=1)
    gy = np.diff(gray, axis=0)
    mag_x = np.zeros_like(gray)
    mag_x[:, :-1] = np.abs(gx)
    mag_y = np.zeros_like(gray)
    mag_y[:-1, :] = np.abs(gy)
    mag = np.sqrt(mag_x**2 + mag_y**2)
    edge_pixels = np.mean(mag > 30)  # threshold
    return float(edge_pixels)

def compute_color_variation(img: Image.Image) -> float:
    """Color variation as std of hue channel."""
    hsv = img.convert("HSV")
    arr = np.array(hsv)
    hue = arr[:, :, 0].flatten()
    return float(np.std(hue)) / 128.0

def compute_symmetry_score(img: Image.Image) -> float:
    """Horizontal symmetry by comparing left and right halves."""
    arr = np.array(img.convert("L")) / 255.0
    h, w = arr.shape
    left = arr[:, :w//2]
    right = np.fliplr(arr[:, -w//2:])
    if left.shape[1] != right.shape[1]:
        right = right[:, :left.shape[1]]
    diff = np.mean(np.abs(left - right))
    return float(1.0 - diff)

def compute_color_harmony_score(img: Image.Image) -> float:
    """Harmony based on hue histogram uniformity."""
    hsv = img.convert("HSV")
    arr = np.array(hsv)
    hue = arr[:, :, 0].flatten()
    hist, _ = np.histogram(hue, bins=12, range=(0, 255))
    hist = hist / hist.sum() + 1e-12
    harmony = -np.sum(hist * np.log(hist)) / np.log(12)
    return float(harmony)

def compute_contrast_score(img: Image.Image) -> float:
    """Contrast as std of grayscale values."""
    gray = np.array(img.convert("L")).flatten()
    contrast = np.std(gray) / 128.0
    return float(min(contrast, 1.0))

def compute_visual_complexity(entropy: float, edge_density: float, color_var: float) -> float:
    """Weighted combination of analysis metrics."""
    return 0.4 * entropy + 0.3 * edge_density + 0.3 * color_var

def extract_dominant_colors(img: Image.Image, n_colors: int = 5) -> List[str]:
    """Extract dominant colors as hex strings using quantization (RGB mode)."""
    # Must convert to RGB because quantize doesn't support RGBA
    rgb_img = img.convert("RGB")
    quantized = rgb_img.quantize(colors=n_colors, method=Image.Quantize.MEDIANCUT)
    palette = quantized.getpalette()
    colors = []
    for i in range(n_colors):
        r = palette[3*i]
        g = palette[3*i + 1]
        b = palette[3*i + 2]
        colors.append(f"#{r:02x}{g:02x}{b:02x}")
    return colors

# ============================================================
# ENHANCED ART GENERATOR
# ============================================================

STYLES = [
    "geometric_circles",
    "flowing_lines",
    "fractal_branches",
    "color_field",
    "voronoi_diagram",
    "particle_system",
    "tessellation",
    "abstract_expressionism"
]

def generate_artwork(image_number: int = 0) -> Dict[str, Any]:
    width = CONFIG["CANVAS_WIDTH"]
    height = CONFIG["CANVAS_HEIGHT"]

    style = random.choice(STYLES)
    seed = random.randint(0, 2**32 - 1)
    random.seed(seed)
    np.random.seed(seed % (2**31 - 1))

    scale = random.uniform(0.5, 2.0)
    rotation = random.uniform(0, 360)
    complexity = random.randint(1, 10)
    noise_level = random.uniform(0, 0.5)
    symmetry = random.choice([True, False])

    bg_color = (random.randint(0, 30), random.randint(0, 30), random.randint(0, 30))
    img = Image.new("RGBA", (width, height), bg_color)
    draw = ImageDraw.Draw(img)

    palette_mode = random.choice(["monochromatic", "analogous", "complementary", "triadic", "random"])
    palette = generate_palette(palette_mode)

    if style == "geometric_circles":
        draw_geometric_circles(draw, width, height, palette, complexity, symmetry)
    elif style == "flowing_lines":
        draw_flowing_lines(draw, width, height, palette, complexity, noise_level)
    elif style == "fractal_branches":
        draw_fractal_branches(draw, width, height, palette, complexity, scale)
    elif style == "color_field":
        draw_color_field(draw, width, height, palette, noise_level)
    elif style == "voronoi_diagram":
        draw_voronoi(draw, width, height, palette, complexity)
    elif style == "particle_system":
        draw_particle_system(draw, width, height, palette, complexity, noise_level)
    elif style == "tessellation":
        draw_tessellation(draw, width, height, palette, complexity)
    elif style == "abstract_expressionism":
        draw_abstract_expressionism(draw, width, height, palette, complexity, noise_level)

    if symmetry:
        img = apply_symmetry(img)

    if rotation != 0:
        img = img.rotate(rotation, resample=Image.BICUBIC, expand=False)

    random.seed()
    np.random.seed()

    artwork_id = str(uuid.uuid4())

    entropy = compute_entropy(img)
    edge_density = compute_edge_density(img)
    color_variation = compute_color_variation(img)
    symmetry_score = compute_symmetry_score(img)
    color_harmony = compute_color_harmony_score(img)
    contrast = compute_contrast_score(img)
    visual_complexity = compute_visual_complexity(entropy, edge_density, color_variation)

    dominant_colors = extract_dominant_colors(img, 5)

    parameters = {
        "scale": scale,
        "rotation": rotation,
        "complexity": complexity,
        "noise_level": noise_level,
        "symmetry": symmetry,
    }

    analysis = {
        "entropy": round(entropy, 4),
        "edge_density": round(edge_density, 4),
        "color_variation": round(color_variation, 4),
        "visual_complexity": round(visual_complexity, 4),
    }

    color_info = {
        "palette": palette,
        "dominant_colors": dominant_colors,
        "contrast": round(contrast, 4),
        "brightness": round(np.mean(np.array(img.convert("L"))) / 255.0, 4),
    }

    evolution_ready = {
        "generation_number": image_number,
        "parent_id": None,
        "mutation_type": None,
    }

    future_ai = {
        "training_ready": True,
        "feature_vector": [],
        "embedding": None,
    }

    scores = {
        "complexity_score": round(visual_complexity, 4),
        "symmetry_score": round(symmetry_score, 4),
        "color_harmony_score": round(color_harmony, 4),
        "contrast_score": round(contrast, 4),
    }

    generation_info = {
        "seed": seed,
        "style": style,
        "algorithm": f"style:{style}",
        "formulas_used": [style],
        "parameters": parameters,
    }

    image_info = {
        "image_number": image_number,
        "filename": f"{artwork_id}.png",
        "path": None,
        "resolution": f"{width}x{height}",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

    metadata = {
        "uuid": artwork_id,
        "image_info": image_info,
        "generation_info": generation_info,
        "color_info": color_info,
        "analysis": analysis,
        "evolution_ready": evolution_ready,
        "future_ai": future_ai,
        "scores": scores,
    }

    return {
        "image": img,
        "metadata": metadata,
        "uuid": artwork_id,
        "seed": seed,
        "style": style,
    }

# ============================================================
# PALETTE GENERATION
# ============================================================

def generate_palette(mode: str) -> List[str]:
    if mode == "monochromatic":
        base_hue = random.random()
        sat = random.uniform(0.3, 0.8)
        colors = []
        for _ in range(5):
            lightness = random.uniform(0.2, 0.9)
            rgb = tuple(int(c * 255) for c in hls_to_rgb(base_hue, lightness, sat))
            colors.append(f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}")
        return colors
    elif mode == "analogous":
        base_hue = random.random()
        sat = random.uniform(0.3, 0.8)
        colors = []
        for shift in [-0.05, 0, 0.05, 0.1, -0.1]:
            hue = (base_hue + shift) % 1.0
            lightness = random.uniform(0.3, 0.7)
            rgb = tuple(int(c * 255) for c in hls_to_rgb(hue, lightness, sat))
            colors.append(f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}")
        return colors
    elif mode == "complementary":
        base_hue = random.random()
        sat = random.uniform(0.4, 0.9)
        comp_hue = (base_hue + 0.5) % 1.0
        colors = []
        for _ in range(3):
            lightness = random.uniform(0.3, 0.7)
            rgb = tuple(int(c * 255) for c in hls_to_rgb(base_hue, lightness, sat))
            colors.append(f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}")
        for _ in range(2):
            lightness = random.uniform(0.3, 0.7)
            rgb = tuple(int(c * 255) for c in hls_to_rgb(comp_hue, lightness, sat))
            colors.append(f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}")
        return colors
    elif mode == "triadic":
        base_hue = random.random()
        sat = random.uniform(0.4, 0.9)
        hues = [base_hue, (base_hue + 1/3) % 1.0, (base_hue + 2/3) % 1.0]
        colors = []
        for hue in hues:
            for _ in range(2):
                lightness = random.uniform(0.3, 0.7)
                rgb = tuple(int(c * 255) for c in hls_to_rgb(hue, lightness, sat))
                colors.append(f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}")
        return colors[:5]
    else:  # random
        return [f"#{random.randint(0,255):02x}{random.randint(0,255):02x}{random.randint(0,255):02x}" for _ in range(5)]

def hls_to_rgb(h, l, s):
    import colorsys
    r, g, b = colorsys.hls_to_rgb(h, l, s)
    return r, g, b

# ============================================================
# DRAWING FUNCTIONS
# ============================================================

def hex_to_rgba(hex_color, alpha=None):
    hex_color = hex_color.lstrip('#')
    r = int(hex_color[0:2], 16)
    g = int(hex_color[2:4], 16)
    b = int(hex_color[4:6], 16)
    if alpha is None:
        alpha = random.randint(80, 200)
    return (r, g, b, alpha)

def draw_geometric_circles(draw, w, h, palette, complexity, symmetry):
    num_circles = 30 + complexity * 20
    for _ in range(num_circles):
        color = hex_to_rgba(random.choice(palette))
        x = random.randint(0, w)
        y = random.randint(0, h)
        r = random.randint(5, 200)
        draw.ellipse([x-r, y-r, x+r, y+r], fill=color, outline=None)

def draw_flowing_lines(draw, w, h, palette, complexity, noise):
    num_lines = 20 + complexity * 10
    for _ in range(num_lines):
        color = hex_to_rgba(random.choice(palette))
        points = []
        x = random.randint(0, w)
        y = random.randint(0, h)
        for _ in range(random.randint(2, 5)):
            x = min(max(x + random.randint(-150, 150), 0), w)
            y = min(max(y + random.randint(-150, 150), 0), h)
            points.append((x, y))
        if len(points) >= 2:
            draw.line(points, fill=color, width=random.randint(1, 7))

def draw_fractal_branches(draw, w, h, palette, complexity, scale):
    def branch(x1, y1, angle, length, depth, max_depth):
        if depth > max_depth or length < 2:
            return
        x2 = x1 + length * math.cos(angle)
        y2 = y1 + length * math.sin(angle)
        color = hex_to_rgba(random.choice(palette))
        draw.line([(x1, y1), (x2, y2)], fill=color, width=max(1, int(length/5)))
        new_length = length * (0.6 + random.uniform(-0.1, 0.1))
        branch(x2, y2, angle + math.radians(20), new_length, depth+1, max_depth)
        branch(x2, y2, angle - math.radians(20), new_length, depth+1, max_depth)

    num_trees = max(1, complexity // 2)
    for _ in range(num_trees):
        start_x = random.randint(w//4, 3*w//4)
        start_y = h - random.randint(100, 200)
        angle = -math.pi/2 + random.uniform(-0.5, 0.5)
        branch(start_x, start_y, angle, 150*scale, 0, 10)

def draw_color_field(draw, w, h, palette, noise):
    for _ in range(50):
        color = hex_to_rgba(random.choice(palette), alpha=random.randint(5, 40))
        x1 = random.randint(0, w)
        y1 = random.randint(0, h)
        x2 = x1 + random.randint(50, 400)
        y2 = y1 + random.randint(50, 400)
        draw.rectangle([x1, y1, x2, y2], fill=color)

def draw_voronoi(draw, w, h, palette, complexity):
    points = [(random.randint(0, w), random.randint(0, h)) for _ in range(10 + complexity*5)]
    for (px, py) in points:
        color = hex_to_rgba(random.choice(palette))
        max_r = random.randint(50, 200)
        for r in range(max_r, 0, -5):
            alpha = int(255 * (r / max_r) * 0.3)
            draw.ellipse([px-r, py-r, px+r, py+r], fill=(color[0], color[1], color[2], alpha))

def draw_particle_system(draw, w, h, palette, complexity, noise):
    for _ in range(complexity * 30):
        color = hex_to_rgba(random.choice(palette))
        x = random.randint(0, w)
        y = random.randint(0, h)
        steps = random.randint(20, 100)
        for _ in range(steps):
            x += random.randint(-5, 5)
            y += random.randint(-5, 5)
            x = max(0, min(x, w))
            y = max(0, min(y, h))
            draw.point((x, y), fill=color)

def draw_tessellation(draw, w, h, palette, complexity):
    tile_size = max(10, 200 - complexity * 10)
    for x in range(0, w, tile_size):
        for y in range(0, h, tile_size):
            color = hex_to_rgba(random.choice(palette))
            draw.rectangle([x, y, x+tile_size, y+tile_size], fill=color)

def draw_abstract_expressionism(draw, w, h, palette, complexity, noise):
    for _ in range(100 + complexity * 30):
        color = hex_to_rgba(random.choice(palette), alpha=random.randint(30, 150))
        num_vertices = random.randint(3, 6)
        points = [(random.randint(0, w), random.randint(0, h)) for _ in range(num_vertices)]
        draw.polygon(points, fill=color)

def apply_symmetry(img: Image.Image) -> Image.Image:
    w, h = img.size
    left = img.crop((0, 0, w//2, h))
    right = left.transpose(Image.FLIP_LEFT_RIGHT)
    img.paste(right, (w//2, 0))
    return img

# ============================================================
# IMAGE STORAGE
# ============================================================

def ensure_image_dir():
    img_dir = Path(CONFIG["IMAGE_FOLDER"])
    img_dir.mkdir(parents=True, exist_ok=True)
    return img_dir

def save_image(img: Image.Image, artwork_uuid: str) -> str:
    img_dir = ensure_image_dir()
    filename = f"{artwork_uuid}.png"
    filepath = img_dir / filename
    try:
        img.save(filepath, format="PNG")
        logging.info(f"Image saved: {filepath}")
        return str(filepath.resolve())
    except Exception as e:
        logging.error(f"Failed to save image {filepath}: {safe_str(e)}")
        raise

# ============================================================
# API (FastAPI)
# ============================================================

def create_fastapi_app() -> FastAPI:
    app = FastAPI(title=CONFIG["APP_NAME"], version=CONFIG["VERSION"])

    @app.on_event("startup")
    async def startup_event():
        await init_database()

    @app.on_event("shutdown")
    async def shutdown_event():
        await close_database()

    @app.get("/")
    async def root():
        return {"app": CONFIG["APP_NAME"], "version": CONFIG["VERSION"]}

    @app.get("/health")
    async def health():
        mongo_status = "disconnected"
        if mongo_client:
            try:
                await mongo_client.admin.command("ping")
                mongo_status = "connected"
            except Exception:
                mongo_status = "error"
        return {"status": "ok", "mongodb": mongo_status}

    @app.post("/generate")
    async def api_generate():
        start_time = time.time()
        try:
            global generated_count
            generated_count += 1
            image_number = generated_count

            loop = asyncio.get_running_loop()
            result = await loop.run_in_executor(None, generate_artwork, image_number)
            img = result["image"]
            metadata = result["metadata"]
            artwork_uuid = result["uuid"]
            gen_time = time.time() - start_time

            filepath = await loop.run_in_executor(None, save_image, img, artwork_uuid)
            metadata["image_info"]["path"] = filepath
            metadata["image_info"]["filename"] = f"{artwork_uuid}.png"
            metadata["generation_info"]["generation_time"] = round(gen_time, 4)

            doc = {
                **metadata,
                "width": CONFIG["CANVAS_WIDTH"],
                "height": CONFIG["CANVAS_HEIGHT"],
                "generator_version": CONFIG["GENERATOR_VERSION"],
                "application_version": CONFIG["VERSION"],
                "image_format": "PNG",
            }
            await insert_artwork(doc)

            return {
                "success": True,
                "artwork": {
                    "uuid": artwork_uuid,
                    "filename": f"{artwork_uuid}.png",
                    "file_path": filepath,
                    "seed": result["seed"],
                    "style": result["style"],
                    "generation_time": round(gen_time, 4),
                }
            }
        except Exception as e:
            tb = traceback.format_exc()
            logging.error(f"API /generate error:\n{tb}")
            detail = safe_str(e)
            raise HTTPException(status_code=500, detail=detail)

    @app.get("/latest")
    async def api_latest():
        doc = await artworks_collection.find_one(sort=[("_id", -1)])
        if doc:
            doc["_id"] = str(doc["_id"])
            return doc
        raise HTTPException(status_code=404, detail="No artworks found.")

    @app.get("/artworks")
    async def api_artworks():
        docs = []
        async for doc in artworks_collection.find():
            doc["_id"] = str(doc["_id"])
            docs.append(doc)
        return docs

    return app

def run_api_server():
    global fastapi_app
    fastapi_app = create_fastapi_app()
    uvicorn.run(fastapi_app, host="127.0.0.1", port=CONFIG["API_PORT"], log_level="info")

# ============================================================
# UI (Tkinter + ttkbootstrap)
# ============================================================

class App(ttk.Window):
    def __init__(self):
        super().__init__(themename=CONFIG["THEME"])
        self.title(f"{CONFIG['APP_NAME']} v{CONFIG['VERSION']}")
        self.geometry("1400x900")
        self.minsize(1200, 800)

        self.current_preview_image: Optional[Image.Image] = None
        self.current_preview_tk: Optional[tk.PhotoImage] = None

        self.api_status_var = tk.StringVar(value="Checking...")
        self.mongo_status_var = tk.StringVar(value="Checking...")
        self.counter_var = tk.StringVar(value="0")
        self.filename_var = tk.StringVar(value="-")
        self.uuid_var = tk.StringVar(value="-")
        self.save_location_var = tk.StringVar(value="-")

        self.build_ui()
        self.update_status_threaded()
        self.after(5000, self.update_status_threaded)

    def build_ui(self):
        main_frame = ttk.Frame(self, padding=10)
        main_frame.pack(fill=BOTH, expand=YES)

        button_frame = ttk.Frame(main_frame)
        button_frame.pack(fill=X, pady=(0, 10))

        ttk.Button(button_frame, text="Generate Art", command=self.generate_art, bootstyle=PRIMARY).pack(side=LEFT, padx=5)
        ttk.Button(button_frame, text="Generate 10 Images", command=self.generate_ten_art, bootstyle=SUCCESS).pack(side=LEFT, padx=5)
        ttk.Button(button_frame, text="Clear Preview", command=self.clear_preview, bootstyle=WARNING).pack(side=LEFT, padx=5)
        ttk.Button(button_frame, text="Save Image", command=self.save_image_dialog, bootstyle=INFO).pack(side=LEFT, padx=5)
        ttk.Button(button_frame, text="Open Images Folder", command=self.open_images_folder, bootstyle=SECONDARY).pack(side=LEFT, padx=5)
        ttk.Button(button_frame, text="Training (Coming Soon)", state=DISABLED).pack(side=LEFT, padx=5)
        ttk.Button(button_frame, text="Exit", command=self.exit_app, bootstyle=DANGER).pack(side=RIGHT, padx=5)

        middle_frame = ttk.Frame(main_frame)
        middle_frame.pack(fill=BOTH, expand=YES, pady=10)

        preview_frame = ttk.LabelFrame(middle_frame, text="Preview (scaled to fit)")
        preview_frame.pack(side=LEFT, fill=BOTH, expand=YES, padx=(0, 10))
        self.preview_canvas = tk.Canvas(preview_frame, bg="black", highlightthickness=0)
        self.preview_canvas.pack(fill=BOTH, expand=YES, padx=5, pady=5)

        right_frame = ttk.Frame(middle_frame)
        right_frame.pack(side=RIGHT, fill=BOTH, expand=NO, padx=(10, 0))

        log_frame = ttk.LabelFrame(right_frame, text="Log Console")
        log_frame.pack(fill=BOTH, expand=YES, pady=(0, 10))
        self.log_text = ScrolledText(log_frame, height=15, width=60, state=DISABLED)
        self.log_text.pack(fill=BOTH, expand=YES, padx=5, pady=5)

        status_frame = ttk.LabelFrame(right_frame, text="Status")
        status_frame.pack(fill=X, pady=(0, 10))
        status_grid = ttk.Frame(status_frame)
        status_grid.pack(fill=X, padx=5, pady=5)

        ttk.Label(status_grid, text="API Status:").grid(row=0, column=0, sticky=W, padx=5, pady=2)
        ttk.Label(status_grid, textvariable=self.api_status_var).grid(row=0, column=1, sticky=W, padx=5, pady=2)
        ttk.Label(status_grid, text="MongoDB Status:").grid(row=1, column=0, sticky=W, padx=5, pady=2)
        ttk.Label(status_grid, textvariable=self.mongo_status_var).grid(row=1, column=1, sticky=W, padx=5, pady=2)
        ttk.Label(status_grid, text="Generated Images:").grid(row=2, column=0, sticky=W, padx=5, pady=2)
        ttk.Label(status_grid, textvariable=self.counter_var).grid(row=2, column=1, sticky=W, padx=5, pady=2)
        ttk.Label(status_grid, text="Current Filename:").grid(row=3, column=0, sticky=W, padx=5, pady=2)
        ttk.Label(status_grid, textvariable=self.filename_var).grid(row=3, column=1, sticky=W, padx=5, pady=2)
        ttk.Label(status_grid, text="Current UUID:").grid(row=4, column=0, sticky=W, padx=5, pady=2)
        ttk.Label(status_grid, textvariable=self.uuid_var).grid(row=4, column=1, sticky=W, padx=5, pady=2)
        ttk.Label(status_grid, text="Save Location:").grid(row=5, column=0, sticky=W, padx=5, pady=2)
        ttk.Label(status_grid, textvariable=self.save_location_var).grid(row=5, column=1, sticky=W, padx=5, pady=2)

        self.status_bar = ttk.Label(main_frame, text="Ready", relief=SUNKEN, anchor=W, padding=5)
        self.status_bar.pack(fill=X, pady=(10, 0))

    def log(self, message: str):
        self.log_text.configure(state=NORMAL)
        self.log_text.insert(END, message + "\n")
        self.log_text.see(END)
        self.log_text.configure(state=DISABLED)
        logging.info(message)

    def set_status(self, text: str):
        self.status_bar.config(text=text)

    def update_preview(self, image: Image.Image):
        self.current_preview_image = image
        canvas_width = self.preview_canvas.winfo_width()
        canvas_height = self.preview_canvas.winfo_height()
        if canvas_width < 10: canvas_width = 500
        if canvas_height < 10: canvas_height = 500
        img_copy = image.copy()
        img_copy.thumbnail((canvas_width, canvas_height), Image.Resampling.LANCZOS)
        self.current_preview_tk = tk.PhotoImage(img_copy)
        self.preview_canvas.delete("all")
        self.preview_canvas.create_image(canvas_width // 2, canvas_height // 2, image=self.current_preview_tk, anchor=CENTER)

    def clear_preview(self):
        self.preview_canvas.delete("all")
        self.current_preview_image = None
        self.current_preview_tk = None
        self.filename_var.set("-")
        self.uuid_var.set("-")
        self.save_location_var.set("-")
        self.log("Preview cleared.")

    def generate_art(self):
        try:
            self.set_status("Generating art...")
            resp = requests.post(f"http://127.0.0.1:{CONFIG['API_PORT']}/generate", timeout=15)
            if resp.status_code == 200:
                data = resp.json()
                if data.get("success"):
                    artwork = data["artwork"]
                    file_path = artwork["file_path"]
                    img = Image.open(file_path)
                    self.update_preview(img)
                    self.counter_var.set(str(generated_count))
                    self.uuid_var.set(artwork["uuid"])
                    self.filename_var.set(artwork["filename"])
                    self.save_location_var.set(file_path)
                    self.log(f"Generated: {artwork['filename']} (style: {artwork.get('style', 'unknown')})")
                    self.set_status("Art generated successfully.")
                else:
                    raise Exception("API returned failure.")
            else:
                detail = safe_str(resp.json().get("detail", f"HTTP {resp.status_code}"))
                raise Exception(detail)
        except Exception as e:
            err_msg = safe_str(e)
            self.log(f"Error generating art: {err_msg}")
            messagebox.showerror("Generation Error", err_msg)
            self.set_status("Generation failed.")

    def generate_ten_art(self):
        def worker():
            self.set_status("Generating 10 images...")
            for i in range(10):
                try:
                    resp = requests.post(f"http://127.0.0.1:{CONFIG['API_PORT']}/generate", timeout=30)
                    if resp.status_code == 200:
                        data = resp.json()
                        if data.get("success"):
                            artwork = data["artwork"]
                            self.after(0, self.update_after_batch_gen, artwork)
                        else:
                            self.after(0, self.log, f"Batch failure on image {i+1}")
                    else:
                        detail = resp.json().get("detail", f"HTTP {resp.status_code}")
                        self.after(0, self.log, f"API error {detail} on image {i+1}")
                except Exception as e:
                    self.after(0, self.log, f"Error in batch: {safe_str(e)}")
            self.after(0, self.set_status, "Batch generation complete.")
        threading.Thread(target=worker, daemon=True).start()

    def update_after_batch_gen(self, artwork: dict):
        file_path = artwork["file_path"]
        try:
            img = Image.open(file_path)
            self.update_preview(img)
            self.uuid_var.set(artwork["uuid"])
            self.filename_var.set(artwork["filename"])
            self.save_location_var.set(file_path)
            self.counter_var.set(str(generated_count))
            self.log(f"Batch: Generated {artwork['filename']} (style: {artwork.get('style', 'unknown')})")
        except Exception as e:
            self.log(f"Error updating preview: {safe_str(e)}")

    def save_image_dialog(self):
        if self.current_preview_image:
            filepath = filedialog.asksaveasfilename(
                defaultextension=".png",
                filetypes=[("PNG files", "*.png"), ("All files", "*.*")],
                initialfile=self.filename_var.get() if self.filename_var.get() != "-" else "artwork.png"
            )
            if filepath:
                try:
                    self.current_preview_image.save(filepath)
                    self.log(f"Image saved to {filepath}")
                    messagebox.showinfo("Saved", f"Image saved to {filepath}")
                except Exception as e:
                    messagebox.showerror("Save Error", safe_str(e))
        else:
            messagebox.showwarning("No Image", "There is no image to save.")

    def open_images_folder(self):
        img_dir = Path(CONFIG["IMAGE_FOLDER"])
        if not img_dir.exists():
            img_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(img_dir.resolve()))
        except Exception as e:
            messagebox.showerror("Error", f"Could not open folder: {safe_str(e)}")

    def update_status_threaded(self):
        def check():
            api_ok = False
            try:
                resp = requests.get(f"http://127.0.0.1:{CONFIG['API_PORT']}/health", timeout=2)
                if resp.status_code == 200:
                    api_ok = True
            except Exception:
                pass
            self.api_status_var.set("Online" if api_ok else "Offline")

            mongo_ok = False
            if mongo_client:
                try:
                    if api_ok:
                        resp2 = requests.get(f"http://127.0.0.1:{CONFIG['API_PORT']}/health", timeout=2)
                        if resp2.status_code == 200:
                            health_data = resp2.json()
                            mongo_ok = (health_data.get("mongodb") == "connected")
                except Exception:
                    pass
            self.mongo_status_var.set("Connected" if mongo_ok else "Disconnected")

        threading.Thread(target=check, daemon=True).start()
        self.after(5000, self.update_status_threaded)

    def exit_app(self):
        if messagebox.askokcancel("Exit", "Are you sure you want to exit?"):
            self.destroy()

# ============================================================
# MAIN
# ============================================================

def main():
    setup_logging()
    logging.info(f"Starting {CONFIG['APP_NAME']} v{CONFIG['VERSION']}")

    api_thread = threading.Thread(target=run_api_server, daemon=True)
    api_thread.start()
    logging.info("FastAPI server starting...")

    time.sleep(3)

    app = App()
    try:
        app.mainloop()
    finally:
        logging.info("Shutting down...")
        asyncio.run(close_database())
        logging.info("Application exited.")
        sys.exit(0)

if __name__ == "__main__":
    main()