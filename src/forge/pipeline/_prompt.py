"""Prompt construction for canvas-drawing JavaScript tasks."""
from __future__ import annotations

from typing import Dict, Optional, Tuple

from forge.contracts.errors import ValidationError
from forge.contracts.types import GenerativeTask

# variant name -> template id (template ids are stable, recorded with results)
PROMPT_VARIANTS: Dict[str, str] = {
    "default": "canvas-js/v1/default",
    "concise": "canvas-js/v1/concise",
    "stepwise": "canvas-js/v1/stepwise",
}
DEFAULT_VARIANT = "default"
MAX_FEEDBACK_CHARS = 4000
MAX_TASK_CHARS = 8000

_SYSTEM_BASE = (
    "You write plain browser JavaScript that draws on an existing HTML canvas.\n"
    "Rules:\n"
    "- The page already contains <canvas id=\"forge-canvas\" width=\"{w}\" height=\"{h}\"> ({w}x{h} pixels) "
    "on a white background. Get it with document.getElementById('forge-canvas'). "
    "Do not create a new canvas, page or HTML.\n"
    "- Use only standard browser APIs (Canvas 2D is preferred). No external resources, libraries, "
    "images, fonts or files. No import, require(), fetch, XMLHttpRequest, WebSocket or any network access.\n"
    "- The code runs once after the page has loaded; draw immediately, do not wait for load events.\n"
    "- Do not use alert(), prompt(), confirm() or infinite loops; animations must use requestAnimationFrame.\n"
    "- Output exactly one ```javascript code block containing the complete program, without an HTML wrapper."
)

_VARIANT_SYSTEM = {
    "default": "",
    "concise": "\n- Keep the program short. Output only the code block, no explanation.",
    "stepwise": ("\n- Think step by step: first write a short plan as // comments at the top of the code "
                 "(layout, colours, coordinates), then implement it."),
}


def build_prompt(task: GenerativeTask, *, feedback: Optional[str] = None,
                 variant: Optional[str] = None) -> Tuple[str, str]:
    """Return ``(system, prompt)`` for ``task``. Unknown variants raise ValidationError."""
    name = variant or DEFAULT_VARIANT
    if name not in PROMPT_VARIANTS:
        raise ValidationError("unknown prompt variant %r" % name, details={"variants": sorted(PROMPT_VARIANTS)})
    if not isinstance(task.prompt, str) or not task.prompt.strip():
        raise ValidationError("task prompt is empty", details={"task_id": task.id})
    w, h = int(task.width), int(task.height)
    if w <= 0 or h <= 0:
        raise ValidationError("task canvas size must be positive", details={"width": w, "height": h})
    system = _SYSTEM_BASE.format(w=w, h=h) + _VARIANT_SYSTEM[name]
    text = task.prompt.strip()
    if len(text) > MAX_TASK_CHARS:
        text = text[:MAX_TASK_CHARS] + " [truncated]"
    parts = ["Task: " + text, "Canvas: %d x %d pixels, id \"forge-canvas\"." % (w, h)]
    if feedback is not None and str(feedback).strip():
        fb = str(feedback).strip()
        if len(fb) > MAX_FEEDBACK_CHARS:
            fb = fb[:MAX_FEEDBACK_CHARS] + " [truncated]"
        parts.append("Feedback on your previous attempt (fix these problems and output the full corrected "
                     "program):\n" + fb)
    if name == "concise":
        parts.append("Respond with the ```javascript block only.")
    elif name == "stepwise":
        parts.append("Start the code with a brief // plan, then the implementation.")
    return system, "\n\n".join(parts)
