"""Safe path reader for webhook JSON payloads and responses (Task 9)."""

from __future__ import annotations

MISSING = object()


def read_path(data, path: str | None):
	"""Read a dotted key / integer index path from a JSON-like dict/list structure.

	Args:
		data: Root dict or list to traverse.
		path: Dotted path string (e.g. ``"meta.id"`` or ``"items.0.name"``).

	Returns:
		Any: The resolved value (including falsy values like ``0``, ``False``, ``""``,
			or ``None``), or ``MISSING`` if the path is invalid or not found.

	Raises:
		None.

	Side Effects:
		None.
	"""
	if not path or not isinstance(path, str) or not isinstance(data, (dict, list)):
		return MISSING

	segments = path.split(".")
	if any(seg == "" for seg in segments):
		return MISSING

	cur = data
	for seg in segments:
		if isinstance(cur, dict):
			if seg not in cur:
				return MISSING
			cur = cur[seg]
		elif isinstance(cur, list):
			if not seg.isdigit():
				return MISSING
			idx = int(seg)
			if idx < 0 or idx >= len(cur):
				return MISSING
			cur = cur[idx]
		else:
			return MISSING
	return cur
