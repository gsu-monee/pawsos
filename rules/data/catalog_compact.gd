class_name CatalogCompact
extends RefCounted

























const FORMAT: = 1

const KIND_STRING: = 0
const KIND_ARRAY: = 1
const KIND_DICT: = 2



const KIND_INT: = 3





static func pack(items: Dictionary) -> Dictionary:
	var state: = {"kinds": [], "table": [], "index": {}}
	var orders: Array = []
	var order_index: = {}
	var rows: Array = []
	for key in items:
		var entry: Dictionary = items[key]
		var keys: Array = entry.keys()
		var order_key: = var_to_bytes(keys)
		if not order_index.has(order_key):
			var refs: Array = []
			for k in keys:
				refs.append(_ref(state, k))
			order_index[order_key] = orders.size()
			orders.append(refs)
		var row: Array = [_ref(state, key), order_index[order_key]]
		for k in keys:
			row.append(_encode(state, entry[k]))
		rows.append(row)
	return {"format": FORMAT, "kinds": PackedByteArray(state["kinds"]), "table": state["table"], 
		"orders": orders, "rows": rows}



static func unpack(data: Dictionary) -> Dictionary:
	if int(data.get("format", 0)) != FORMAT:
		push_error("CatalogCompact: formato %s non riconosciuto" % str(data.get("format")))
		return {}
	var kinds: PackedByteArray = data["kinds"]
	var table: Array = data["table"]
	var built: Array = []
	built.resize(table.size())

	for i in table.size():
		match kinds[i]:
			KIND_STRING, KIND_INT:
				built[i] = table[i]
			KIND_ARRAY:
				var src: Array = table[i]
				var arr: Array = []
				arr.resize(src.size())
				for j in src.size():
					var v = src[j]
					arr[j] = built[v] if typeof(v) == TYPE_INT else v
				arr.make_read_only()
				built[i] = arr
			KIND_DICT:
				var pairs: Array = table[i]
				var dict: = {}
				for j in range(0, pairs.size(), 2):
					var v = pairs[j + 1]
					dict[built[pairs[j]]] = built[v] if typeof(v) == TYPE_INT else v
				dict.make_read_only()
				built[i] = dict
	var orders: Array = []
	for refs in data["orders"]:
		var keys: Array = []
		for r in refs:
			keys.append(built[r])
		orders.append(keys)
	var items: = {}
	for row in data["rows"]:
		var keys: Array = orders[row[1]]
		var entry: = {}
		for j in keys.size():
			var v = row[j + 2]
			entry[keys[j]] = built[v] if typeof(v) == TYPE_INT else v
		items[built[row[0]]] = entry
	return items


static func _encode(state: Dictionary, value) -> Variant:
	match typeof(value):
		TYPE_STRING, TYPE_ARRAY, TYPE_DICTIONARY, TYPE_INT, TYPE_STRING_NAME:
			return _ref(state, value)
	return value




static func _ref(state: Dictionary, value) -> int:


	var canon: = var_to_bytes(value)
	var index: Dictionary = state["index"]
	if index.has(canon):
		return index[canon]
	var kind: = KIND_STRING
	var stored: Variant = value
	match typeof(value):
		TYPE_ARRAY:
			kind = KIND_ARRAY
			var out: Array = []
			for v in value:
				out.append(_encode(state, v))
			stored = out
		TYPE_DICTIONARY:
			kind = KIND_DICT
			var pairs: Array = []
			for k in value:
				pairs.append(_ref(state, k))
				pairs.append(_encode(state, value[k]))
			stored = pairs
		TYPE_INT:
			kind = KIND_INT
		TYPE_STRING_NAME:
			stored = String(value)
	(state["kinds"] as Array).append(kind)
	(state["table"] as Array).append(stored)
	index[canon] = (state["table"] as Array).size() - 1
	return index[canon]
