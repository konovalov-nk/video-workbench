local result = false

mp.add_key_binding("a", "switch-ab", function()
    result = not result
    mp.set_property("glsl-shader-opts", "SHOW_RESULT=" .. (result and "1" or "0"))
    mp.osd_message(result and "B: encode" or "A: original")
end)

mp.register_event("file-loaded", function()
    result = false
    mp.set_property("glsl-shader-opts", "SHOW_RESULT=0")
    mp.osd_message("A: original | a: A/B", 3)
end)
