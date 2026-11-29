extends SceneTree

# Dumps the item catalog as hash -> {name, base, props, cost, sellValue} into
# out/catalog_hashes.json, which tools/fish_farm.py and tools/fish_autofarm.py
# read.
#
# The catalog ships as a custom binary container (data/catalog_compact.bin). It
# can only be decoded by the game's own CatalogCompact helper, so Godot does
# this, not Python. tools/carve_pck.py produces the .bin from the live PCK.
#
#   make catalog GODOT_BIN=/path/to/Godot
#   make tables-refresh                 # carve + this dump + lock stamp
#
# Exits non-zero when anything is missing, so a Makefile pipeline stops instead
# of leaving a stale out/catalog_hashes.json looking fresh.

const SRC := "res://data/catalog_compact.bin"
const OUT := "res://out/catalog_hashes.json"

# Variant type 27 is Dictionary, so a serialized Dictionary starts with the
# little-endian header 1b 00 00 00. A PCK carve may prepend padding; find the
# container by its header instead of assuming it starts at byte 0. Match all
# four bytes: 0x1b appears often inside compressed data.
const OFFSET_LIMIT := 4096


func _container_offset(raw: PackedByteArray) -> int:
	var limit: int = mini(raw.size() - 4, OFFSET_LIMIT)
	for i in range(limit):
		if raw[i] == 27 and raw[i + 1] == 0 and raw[i + 2] == 0 and raw[i + 3] == 0:
			return i
	return -1


func _init() -> void:
	var code := _run()
	quit(code)


func _run() -> int:
	if not FileAccess.file_exists(SRC):
		push_error(
			"%s is missing; run: make tables-refresh (needs the live PCK)" % SRC
		)
		return 1

	var raw := FileAccess.get_file_as_bytes(SRC)
	if raw.is_empty():
		push_error("cannot read %s" % SRC)
		return 1

	var off := _container_offset(raw)
	if off < 0:
		push_error("no Dictionary header in the first %d bytes of %s; re-carve it" % [OFFSET_LIMIT, SRC])
		return 1

	var packed: Variant = bytes_to_var(raw.slice(off))
	if not packed is Dictionary:
		push_error("catalog payload at offset %d is not a Dictionary" % off)
		return 1
	var items: Dictionary = CatalogCompact.unpack(packed)
	if items.is_empty():
		push_error("CatalogCompact.unpack returned nothing")
		return 1

	var out := {}
	for key in items:
		var e: Dictionary = items[key]
		if not e.has("h"):
			continue
		# `a` carries the economy attributes: cost drives sell value, and an
		# explicit `sv` overrides it (see Purchase.sell_value). Emit `sv` as an
		# int: the readers test `isinstance(sv, int)`, and a JSON float would
		# silently disable every explicit sellValue override.
		var attrs: Dictionary = e.get("a", {}) if e.get("a") is Dictionary else {}
		out[str(int(e["h"]))] = {
			"n": str(e.get("n", "")),
			"b": str(e.get("b", "")),
			"t": str(e.get("t", "")),
			"p": e.get("p", []),
			"c": float(attrs.get("cost", 0)),
			"sv": int(attrs.get("sellValue", -1)),
		}

	if out.is_empty():
		push_error("catalog holds no items with a hash; refusing to write an empty table")
		return 1

	DirAccess.make_dir_recursive_absolute(ProjectSettings.globalize_path("res://out"))
	var f := FileAccess.open(OUT, FileAccess.WRITE)
	if f == null:
		push_error("cannot write %s" % OUT)
		return 1
	f.store_string(JSON.stringify(out))
	f.close()
	print("wrote %s (%d items) from %s at offset %d" % [OUT, out.size(), SRC, off])
	return 0
