//!PARAM SHOW_RESULT
//!TYPE float
//!MINIMUM 0.0
//!MAXIMUM 1.0
0.0

//!HOOK LUMA
//!HOOK CHROMA
//!BIND HOOKED

// mpv crops to the left half. Swap halves before it applies the crop.
vec4 hook() {
    return HOOKED_tex(vec2(fract(HOOKED_pos.x + 0.5 * SHOW_RESULT), HOOKED_pos.y));
}
