"use client";

import { ExternalLinkIcon, ZoomInIcon, ZoomOutIcon } from "lucide-react";
import { useLayoutEffect, useRef, useState, type KeyboardEvent, type PointerEvent } from "react";

import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogTitle, DialogTrigger } from "@/components/ui/dialog";
import { cn } from "@/lib/utils";

const STEPS = [0.25, 0.5, 0.75, 1, 1.25, 1.5, 2, 3, 4];
const MIN = STEPS[0];
const MAX = STEPS[STEPS.length - 1];

type Zoom = "fit" | number;

export function ScreenshotViewer({ src, caption }: { src: string; caption: string }) {
  return (
    <figure className="space-y-2">
      <Dialog>
        <DialogTrigger asChild>
          <button
            type="button"
            aria-label={`Open ${caption} full size`}
            className="bg-muted focus-visible:ring-ring/50 block max-h-[32rem] w-full cursor-zoom-in overflow-auto rounded-lg border outline-none focus-visible:ring-3"
          >
            {/* The API serves these at whatever size the page was; next/image would need it up front. */}
            {/* eslint-disable-next-line @next/next/no-img-element */}
            <img src={src} alt={caption} className="w-full" loading="lazy" />
          </button>
        </DialogTrigger>
        <Viewer src={src} caption={caption} />
      </Dialog>
      <figcaption className="text-muted-foreground text-xs">{caption}</figcaption>
    </figure>
  );
}

function Viewer({ src, caption }: { src: string; caption: string }) {
  const viewport = useRef<HTMLDivElement | null>(null);
  const image = useRef<HTMLImageElement | null>(null);
  const [zoom, setZoom] = useState<Zoom>("fit");
  const [natural, setNatural] = useState(0);
  const [viewportWidth, setViewportWidth] = useState(0);
  const drag = useRef<{ x: number; y: number; left: number; top: number } | null>(null);
  // The image point under the cursor (in image pixels at the old scale), kept under it after zooming.
  const anchor = useRef<{
    x: number;
    y: number;
    imageX: number;
    imageY: number;
    ratio: number;
  } | null>(null);

  // jsdom and the first paint report no width; treat fit as natural size until we know.
  const fitScale = natural > 0 && viewportWidth > 0 ? Math.min(1, viewportWidth / natural) : 1;
  const scale = zoom === "fit" ? fitScale : zoom;
  const zoomedPastFit = zoom !== "fit" && zoom > fitScale;

  const scaleRef = useRef(scale);
  useLayoutEffect(() => {
    scaleRef.current = scale;
  }, [scale]);

  function zoomTo(next: number, point?: { x: number; y: number }) {
    const clamped = Math.min(MAX, Math.max(MIN, next));
    const el = viewport.current;
    const img = image.current;
    const ratio = clamped / scaleRef.current;
    if (anchor.current) {
      // A second wheel event before the render: the image hasn't moved yet, so keep the first point.
      anchor.current.ratio *= ratio;
    } else if (el && img && ratio !== 1) {
      const p = point ?? { x: el.clientWidth / 2, y: el.clientHeight / 2 };
      const offset = imageOffset(el, img);
      anchor.current = { ...p, imageX: p.x - offset.x, imageY: p.y - offset.y, ratio };
    }
    // Several wheel events can land before the next render; each builds on the last.
    scaleRef.current = clamped;
    setZoom(clamped);
  }

  function step(direction: 1 | -1) {
    const next =
      direction > 0
        ? STEPS.find((s) => s > scale + 0.001)
        : [...STEPS].reverse().find((s) => s < scale - 0.001);
    if (next !== undefined) zoomTo(next);
  }

  useLayoutEffect(() => {
    const el = viewport.current;
    const a = anchor.current;
    if (!el || !a) return;
    anchor.current = null;
    const img = image.current;
    if (!img) return;
    // Measured after layout, so mx-auto centring and the browser's scroll clamping are both included.
    const offset = imageOffset(el, img);
    el.scrollLeft += offset.x + a.imageX * a.ratio - a.x;
    el.scrollTop += offset.y + a.imageY * a.ratio - a.y;
  }, [zoom]);

  // A callback ref, because the dialog mounts the viewport only once it opens.
  function attachViewport(el: HTMLDivElement | null) {
    viewport.current = el;
    if (!el) return;
    const observer = new ResizeObserver(() => setViewportWidth(el.clientWidth));
    observer.observe(el);
    setViewportWidth(el.clientWidth);
    // React's onWheel is passive, so it can't stop the browser zooming the whole page.
    function onWheel(event: WheelEvent) {
      if (!event.ctrlKey && !event.metaKey) return;
      event.preventDefault();
      const pixels = event.deltaY * (event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? 400 : 1);
      // A mouse notch is 100px on Windows; unclamped that is a 2.7x jump.
      const delta = Math.max(-25, Math.min(25, pixels));
      const rect = el!.getBoundingClientRect();
      zoomTo(scaleRef.current * Math.exp(-delta * 0.01), {
        x: event.clientX - rect.left,
        y: event.clientY - rect.top,
      });
    }
    el.addEventListener("wheel", onWheel, { passive: false });
    return () => {
      observer.disconnect();
      el.removeEventListener("wheel", onWheel);
      viewport.current = null;
    };
  }

  function onKeyDown(event: KeyboardEvent) {
    if (event.ctrlKey || event.metaKey || event.altKey) return;
    if (event.target instanceof HTMLElement && event.target.closest("input, textarea")) return;
    if (event.key === "+" || event.key === "=") step(1);
    else if (event.key === "-" || event.key === "_") step(-1);
    else if (event.key === "0") setZoom("fit");
    else return;
    event.preventDefault();
  }

  function onPointerDown(event: PointerEvent<HTMLDivElement>) {
    if (!zoomedPastFit || event.button !== 0) return;
    const el = event.currentTarget;
    // A press on the viewport's own scrollbar should scroll, not pan.
    if (
      event.target === el &&
      (event.nativeEvent.offsetX >= el.clientWidth || event.nativeEvent.offsetY >= el.clientHeight)
    )
      return;
    drag.current = { x: event.clientX, y: event.clientY, left: el.scrollLeft, top: el.scrollTop };
    el.setPointerCapture?.(event.pointerId);
    event.preventDefault();
  }

  function onPointerMove(event: PointerEvent<HTMLDivElement>) {
    const d = drag.current;
    if (!d) return;
    event.currentTarget.scrollLeft = d.left - (event.clientX - d.x);
    event.currentTarget.scrollTop = d.top - (event.clientY - d.y);
  }

  function endDrag() {
    drag.current = null;
  }

  return (
    <DialogContent
      aria-describedby={undefined}
      onKeyDown={onKeyDown}
      onOpenAutoFocus={() => setZoom("fit")}
      className="flex h-[calc(100dvh-2rem)] max-w-[calc(100vw-2rem)] flex-col gap-0 p-0 sm:max-w-[calc(100vw-2rem)]"
    >
      <div className="flex flex-wrap items-center gap-2 border-b p-3 pr-12">
        <DialogTitle className="mr-auto truncate">{caption}</DialogTitle>
        <Button
          variant="outline"
          size="sm"
          aria-pressed={zoom === "fit"}
          onClick={() => setZoom("fit")}
        >
          Fit
        </Button>
        <Button variant="outline" size="sm" aria-pressed={zoom === 1} onClick={() => zoomTo(1)}>
          100%
        </Button>
        <Button
          variant="outline"
          size="icon-sm"
          aria-label="Zoom out"
          disabled={scale <= MIN + 0.001}
          onClick={() => step(-1)}
        >
          <ZoomOutIcon />
        </Button>
        <output aria-label="Zoom level" className="w-12 text-center text-xs tabular-nums">
          {Math.round(scale * 100)}%
        </output>
        <Button
          variant="outline"
          size="icon-sm"
          aria-label="Zoom in"
          disabled={scale >= MAX - 0.001}
          onClick={() => step(1)}
        >
          <ZoomInIcon />
        </Button>
        <Button variant="ghost" size="sm" asChild>
          <a href={src} target="_blank" rel="noreferrer">
            <ExternalLinkIcon />
            Open in new tab
          </a>
        </Button>
      </div>
      <div
        ref={attachViewport}
        data-testid="screenshot-viewport"
        className={cn(
          "bg-muted min-h-0 flex-1 overflow-auto rounded-b-xl",
          zoomedPastFit && "cursor-grab active:cursor-grabbing",
        )}
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={endDrag}
        onPointerCancel={endDrag}
      >
        {/* eslint-disable-next-line @next/next/no-img-element */}
        <img
          ref={image}
          src={src}
          alt={caption}
          draggable={false}
          onLoad={(event) => setNatural(event.currentTarget.naturalWidth)}
          className="mx-auto block"
          style={
            zoom === "fit" || natural === 0
              ? { maxWidth: "100%" }
              : { width: `${Math.round(natural * zoom)}px`, maxWidth: "none" }
          }
        />
      </div>
    </DialogContent>
  );
}

function imageOffset(viewport: HTMLElement, img: HTMLElement) {
  const v = viewport.getBoundingClientRect();
  const i = img.getBoundingClientRect();
  return { x: i.left - v.left, y: i.top - v.top };
}
