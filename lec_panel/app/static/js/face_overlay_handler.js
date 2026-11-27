/**
 * Face Detection Overlay Handler
 * Draws a box around each face the server reports, on top of the live camera canvas.
 *
 *   green  = matched student (label: "<student id> <name>")
 *   red    = unknown face     (label: "Unknown", or "Move closer" when the face was too small)
 *
 * Server contract (event "face_detection_overlay", one per processed frame, also with an
 * empty list so boxes clear at once):
 *   faces: [{ bbox: {x, y, width, height}  // normalised 0-1 of the frame
 *             recognized: bool, student_id?, name?, confidence?, reason? }]
 *
 * The camera canvas is drawn without mirroring, so no x-flip is needed. The overlay canvas
 * has the same pixel size as the camera canvas (640x480) and is stretched by CSS, so the
 * normalised coordinates need no display-size scaling.
 */

class FaceOverlayHandler {
    constructor(canvasId, overlayId) {
        this.canvas = document.getElementById(canvasId);
        this.overlay = document.getElementById(overlayId);

        if (!this.canvas || !this.overlay) {
            throw new Error('Canvas or overlay element not found');
        }

        // Create overlay canvas
        this.overlayCanvas = document.createElement('canvas');
        this.overlayCanvas.className = 'position-absolute top-0 start-0';
        this.overlayCanvas.style.pointerEvents = 'none';
        this.overlayCanvas.style.zIndex = '10';
        this.overlayCanvas.style.width = '100%';
        this.overlayCanvas.style.height = '100%';

        this.overlay.appendChild(this.overlayCanvas);
        this.ctx = this.overlayCanvas.getContext('2d');

        // Match overlay canvas size to camera canvas
        this.updateCanvasSize();

        // Settings (the page switches call the toggle methods below)
        this.showBoundingBoxes = true;
        this.showLabels = true;
        this.showConfidence = true;
        this.animationEnabled = true;

        // Boxes are removed this long after their result arrived. Results trail the face by
        // the 2 FPS capture rate plus the Celery round trip, so a box that gets no newer
        // result within this time is stale.
        this.minTtlMs = 1500;
        this.maxTtlMs = 5000;
        this.ttlMs = this.minTtlMs;
        this.lastUpdateAt = 0;
        this.intervalEma = 0;   // smoothed time between two results

        // State
        this.detectedFaces = [];
        this.animationFrame = null;   // pending requestAnimationFrame handle (at most one)
        this.expiryTimer = null;      // pending setTimeout handle (at most one)

        // Colours: matched is always green, unknown always red (every scheme keeps that meaning)
        this.colors = {
            recognized: '#28a745',
            unknown: '#dc3545'
        };

        // Animation
        this.pulsePhase = 0;

        // Resize observer
        this.resizeObserver = new ResizeObserver(() => {
            this.updateCanvasSize();
            this.redraw();
        });
        this.resizeObserver.observe(this.canvas);

        console.log('✅ FaceOverlayHandler initialized');
    }

    updateCanvasSize() {
        const rect = this.canvas.getBoundingClientRect();
        // Use actual canvas dimensions, not CSS size, for accurate drawing
        const canvasWidth = this.canvas.width || rect.width;
        const canvasHeight = this.canvas.height || rect.height;

        // Assigning width/height clears a canvas, so only do it when the size changed
        if (this.overlayCanvas.width !== canvasWidth) this.overlayCanvas.width = canvasWidth;
        if (this.overlayCanvas.height !== canvasHeight) this.overlayCanvas.height = canvasHeight;
        this.width = canvasWidth;
        this.height = canvasHeight;
    }

    /**
     * Replace the boxes with the faces of the newest result.
     * An empty list clears the overlay at once.
     */
    updateFaces(faces, frameWidth, frameHeight) {
        const now = Date.now();

        // Results arrive as fast as the server can recognise. When that is slow, a box must
        // stay up longer than the gap to the next result, or the overlay would flash. The
        // lifetime follows 1.5x the smoothed gap, between minTtlMs and maxTtlMs.
        if (this.lastUpdateAt) {
            const gap = now - this.lastUpdateAt;
            this.intervalEma = this.intervalEma ? (0.7 * this.intervalEma + 0.3 * gap) : gap;
            this.ttlMs = Math.min(this.maxTtlMs, Math.max(this.minTtlMs, this.intervalEma * 1.5));
        }
        this.lastUpdateAt = now;

        this.detectedFaces = (faces || [])
            .filter(face => face && face.bbox && face.bbox.x !== undefined)
            .map(face => ({
                ...face,
                timestamp: now,
                frameWidth: frameWidth,
                frameHeight: frameHeight
            }));

        this.scheduleExpiry();
        this.redraw();
    }

    /**
     * Clear all overlays
     */
    clear() {
        this.detectedFaces = [];
        this.lastUpdateAt = 0;
        this.intervalEma = 0;
        this.ttlMs = this.minTtlMs;
        this.cancelAnimation();
        if (this.expiryTimer) {
            clearTimeout(this.expiryTimer);
            this.expiryTimer = null;
        }
        this.ctx.clearRect(0, 0, this.width, this.height);
    }

    cancelAnimation() {
        if (this.animationFrame) {
            cancelAnimationFrame(this.animationFrame);
            this.animationFrame = null;
        }
    }

    /**
     * Drop stale boxes with a timer, so they also disappear when animation is off
     * (a redraw loop only runs while animation is on).
     */
    scheduleExpiry() {
        if (this.expiryTimer) {
            clearTimeout(this.expiryTimer);
            this.expiryTimer = null;
        }
        if (this.detectedFaces.length === 0) return;

        const newest = Math.max(...this.detectedFaces.map(f => f.timestamp));
        const delay = Math.max(0, newest + this.ttlMs - Date.now());
        this.expiryTimer = setTimeout(() => {
            this.expiryTimer = null;
            this.removeStale();
            this.redraw();
        }, delay + 5);
    }

    removeStale() {
        const now = Date.now();
        this.detectedFaces = this.detectedFaces.filter(face => now - face.timestamp < this.ttlMs);
    }

    /**
     * Redraw all face overlays
     */
    redraw() {
        // Never leave two animation loops running: cancel the pending frame first
        this.cancelAnimation();

        if (!this.showBoundingBoxes && !this.showLabels) {
            this.ctx.clearRect(0, 0, this.width, this.height);
            return;
        }

        this.removeStale();
        this.ctx.clearRect(0, 0, this.width, this.height);

        this.detectedFaces.forEach(face => {
            this.drawFace(face);
        });

        // Continue the pulse only while animation is on and a box is on screen
        if (this.animationEnabled && this.detectedFaces.length > 0) {
            this.pulsePhase += 0.05;
            this.animationFrame = requestAnimationFrame(() => {
                this.animationFrame = null;
                this.redraw();
            });
        }
    }

    /**
     * Colour of a face: green when matched, red otherwise
     */
    colorFor(face) {
        return face.recognized ? this.colors.recognized : this.colors.unknown;
    }

    /**
     * Label text: "<student id> <name>" for a match, "Unknown" otherwise
     */
    labelFor(face) {
        if (face.recognized) {
            const idPart = face.student_id ? String(face.student_id) : '';
            const namePart = face.name ? String(face.name) : '';
            let text = `${idPart} ${namePart}`.trim() || 'Matched';
            if (this.showConfidence && typeof face.confidence === 'number' && face.confidence > 0) {
                text += ` (${(face.confidence * 100).toFixed(0)}%)`;
            }
            return text;
        }
        // The confidence of a non-match means nothing to the lecturer, so it is not shown
        return face.reason === 'face_too_small' ? 'Move closer' : 'Unknown';
    }

    /**
     * Draw a single face overlay
     */
    drawFace(face) {
        if (!face.bbox) return;

        // Scale normalised coordinates to canvas size
        const x = face.bbox.x * this.width;
        const y = face.bbox.y * this.height;
        const w = face.bbox.width * this.width;
        const h = face.bbox.height * this.height;

        const color = this.colorFor(face);

        // Fade from 1 to 0.4 over the life of the box
        const age = Date.now() - face.timestamp;
        const opacity = Math.max(0.4, 1 - (age / this.ttlMs) * 0.6);

        if (this.showBoundingBoxes) {
            this.drawBoundingBox(x, y, w, h, color, opacity);
            this.drawCorners(x, y, w, h, color, opacity);
        }

        if (this.showLabels) {
            this.drawLabel(x, y, h, face, color, opacity);
        }
    }

    /**
     * Draw bounding box rectangle
     */
    drawBoundingBox(x, y, w, h, color, opacity) {
        this.ctx.save();

        if (this.animationEnabled) {
            const pulse = Math.sin(this.pulsePhase) * 0.1 + 1;
            this.ctx.lineWidth = 3 * pulse;
        } else {
            this.ctx.lineWidth = 3;
        }

        this.ctx.strokeStyle = this.hexToRgba(color, opacity);
        this.ctx.strokeRect(x, y, w, h);

        // Inner glow
        this.ctx.strokeStyle = this.hexToRgba(color, opacity * 0.3);
        this.ctx.lineWidth = 1;
        this.ctx.strokeRect(x + 2, y + 2, w - 4, h - 4);

        this.ctx.restore();
    }

    /**
     * Draw corner markers
     */
    drawCorners(x, y, w, h, color, opacity) {
        this.ctx.save();
        this.ctx.strokeStyle = this.hexToRgba(color, opacity);
        this.ctx.lineWidth = 4;
        this.ctx.lineCap = 'round';

        const cornerLength = Math.min(w, h) * 0.15;

        // Top-left
        this.ctx.beginPath();
        this.ctx.moveTo(x, y + cornerLength);
        this.ctx.lineTo(x, y);
        this.ctx.lineTo(x + cornerLength, y);
        this.ctx.stroke();

        // Top-right
        this.ctx.beginPath();
        this.ctx.moveTo(x + w - cornerLength, y);
        this.ctx.lineTo(x + w, y);
        this.ctx.lineTo(x + w, y + cornerLength);
        this.ctx.stroke();

        // Bottom-left
        this.ctx.beginPath();
        this.ctx.moveTo(x, y + h - cornerLength);
        this.ctx.lineTo(x, y + h);
        this.ctx.lineTo(x + cornerLength, y + h);
        this.ctx.stroke();

        // Bottom-right
        this.ctx.beginPath();
        this.ctx.moveTo(x + w - cornerLength, y + h);
        this.ctx.lineTo(x + w, y + h);
        this.ctx.lineTo(x + w, y + h - cornerLength);
        this.ctx.stroke();

        this.ctx.restore();
    }

    /**
     * Draw the label above the box (below it when the box is near the top of the frame)
     */
    drawLabel(x, y, h, face, color, opacity) {
        const labelText = this.labelFor(face);

        this.ctx.save();
        this.ctx.font = 'bold 14px Arial, sans-serif';
        const textWidth = this.ctx.measureText(labelText).width;
        const padding = 8;
        const labelWidth = textWidth + padding * 2;
        const labelHeight = 28;

        let labelX = x;
        let labelY = y - labelHeight - 5;

        // If there is no room above the box, place the label below it (box top + HEIGHT)
        if (labelY < 0) {
            labelY = y + h + 5;
        }

        // Keep within canvas bounds
        labelX = Math.max(0, Math.min(labelX, this.width - labelWidth));
        labelY = Math.max(0, Math.min(labelY, this.height - labelHeight));

        const gradient = this.ctx.createLinearGradient(
            labelX, labelY,
            labelX, labelY + labelHeight
        );
        gradient.addColorStop(0, this.hexToRgba(color, opacity * 0.95));
        gradient.addColorStop(1, this.hexToRgba(color, opacity * 0.85));

        this.ctx.fillStyle = gradient;
        this.roundRect(labelX, labelY, labelWidth, labelHeight, 5);
        this.ctx.fill();

        this.ctx.strokeStyle = this.hexToRgba('#ffffff', opacity * 0.3);
        this.ctx.lineWidth = 1;
        this.ctx.stroke();

        this.ctx.fillStyle = this.hexToRgba('#ffffff', opacity);
        this.ctx.textAlign = 'left';
        this.ctx.textBaseline = 'middle';
        this.ctx.fillText(labelText, labelX + padding, labelY + labelHeight / 2);

        this.ctx.restore();
    }

    /**
     * Draw rounded rectangle
     */
    roundRect(x, y, w, h, radius) {
        this.ctx.beginPath();
        this.ctx.moveTo(x + radius, y);
        this.ctx.lineTo(x + w - radius, y);
        this.ctx.quadraticCurveTo(x + w, y, x + w, y + radius);
        this.ctx.lineTo(x + w, y + h - radius);
        this.ctx.quadraticCurveTo(x + w, y + h, x + w - radius, y + h);
        this.ctx.lineTo(x + radius, y + h);
        this.ctx.quadraticCurveTo(x, y + h, x, y + h - radius);
        this.ctx.lineTo(x, y + radius);
        this.ctx.quadraticCurveTo(x, y, x + radius, y);
        this.ctx.closePath();
    }

    /**
     * Convert hex color to rgba
     */
    hexToRgba(hex, alpha) {
        const r = parseInt(hex.slice(1, 3), 16);
        const g = parseInt(hex.slice(3, 5), 16);
        const b = parseInt(hex.slice(5, 7), 16);
        return `rgba(${r}, ${g}, ${b}, ${alpha})`;
    }

    // ========== Page switches ==========

    toggleBoundingBoxes(show) {
        this.showBoundingBoxes = !!show;
        this.redraw();
    }

    toggleLabels(show) {
        this.showLabels = !!show;
        this.redraw();
    }

    toggleConfidence(show) {
        this.showConfidence = !!show;
        this.redraw();
    }

    toggleAnimation(enabled) {
        this.animationEnabled = !!enabled;
        this.redraw();   // redraw() cancels a running loop and restarts it only when enabled
    }

    /**
     * Set custom colors ({recognized, unknown})
     */
    setColors(colors) {
        this.colors = { ...this.colors, ...colors };
        this.redraw();
    }

    /**
     * Named colour schemes of the page's radio buttons. Matched stays green and unknown
     * stays red in every scheme.
     */
    setColorScheme(name) {
        const schemes = {
            default: { recognized: '#28a745', unknown: '#dc3545' },
            neon:    { recognized: '#2bff4f', unknown: '#ff2d55' },
            minimal: { recognized: '#2e7d32', unknown: '#c62828' }
        };
        this.setColors(schemes[name] || schemes.default);
    }

    /**
     * Cleanup
     */
    destroy() {
        this.clear();
        if (this.resizeObserver) {
            this.resizeObserver.disconnect();
        }
        if (this.overlayCanvas.parentNode) {
            this.overlayCanvas.parentNode.removeChild(this.overlayCanvas);
        }
    }
}

// Make available globally
window.FaceOverlayHandler = FaceOverlayHandler;
console.log('✅ FaceOverlayHandler class loaded and exposed globally');