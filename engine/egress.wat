;; Relaxace vektoru časů pěšího odchodu MHD (engine.js: egressCore) po 4 složkách (WebAssembly SIMD).
;; Vektory jsou v paměti po KP = K zaokrouhleno nahoru na násobek 4 (výplň = NO_D, nikdy se nezlepší),
;; od bajtu 16; bajty 0..15 jsou odkládací (nejmenší zlepšená složka na adrese 0).
;;
;; relax(b, vb, w, B, nc): pro každou složku k: nd = vals[b + k] + w; když nd < vals[vb + k] a nd <= B,
;; zapíše nd. b, vb = bajtové adresy vektorů, nc = počet čtveřic. Vrací masku zlepšených složek (bit k),
;; nejmenší zlepšenou hodnotu zapíše na adresu 0 (0x3fffffff, když se nic nezlepšilo).
;;
;; Přeložení (wabt, SIMD je v něm výchozí): wat2wasm egress.wat -o egress.wasm; engine.js nese výsledek jako
;; base64 v EG_WASM (273 B). Bez SIMD počítá engine totéž v JS - tests/test_js_engine.py: test_wasm_egress_matches_js.
(module
  (memory (export "mem") 1)
  (func (export "relax") (param $b i32) (param $vb i32) (param $w i32) (param $B i32) (param $nc i32) (result i32)
    (local $wv v128) (local $Bv v128) (local $nd v128) (local $cur v128) (local $bt v128) (local $mnv v128)
    (local $im i32) (local $sh i32) (local $mn i32) (local $t i32)
    (local.set $wv (i32x4.splat (local.get $w)))
    (local.set $Bv (i32x4.splat (local.get $B)))
    (local.set $mnv (i32x4.splat (i32.const 0x3fffffff)))
    (block $done
      (loop $next
        (br_if $done (i32.eqz (local.get $nc)))
        (local.set $nd (i32x4.add (v128.load (local.get $b)) (local.get $wv)))
        (local.set $cur (v128.load (local.get $vb)))
        (local.set $bt (v128.and (i32x4.lt_s (local.get $nd) (local.get $cur))
                                 (i32x4.le_s (local.get $nd) (local.get $Bv))))
        (v128.store (local.get $vb) (v128.bitselect (local.get $nd) (local.get $cur) (local.get $bt)))
        (local.set $im (i32.or (local.get $im) (i32.shl (i32x4.bitmask (local.get $bt)) (local.get $sh))))
        (local.set $mnv (i32x4.min_s (local.get $mnv) (v128.bitselect (local.get $nd) (local.get $mnv) (local.get $bt))))
        (local.set $b (i32.add (local.get $b) (i32.const 16)))
        (local.set $vb (i32.add (local.get $vb) (i32.const 16)))
        (local.set $sh (i32.add (local.get $sh) (i32.const 4)))
        (local.set $nc (i32.sub (local.get $nc) (i32.const 1)))
        (br $next)))
    ;; nejmenší ze 4 složek
    (local.set $mn (i32x4.extract_lane 0 (local.get $mnv)))
    (local.set $t (i32x4.extract_lane 1 (local.get $mnv)))
    (local.set $mn (select (local.get $t) (local.get $mn) (i32.lt_s (local.get $t) (local.get $mn))))
    (local.set $t (i32x4.extract_lane 2 (local.get $mnv)))
    (local.set $mn (select (local.get $t) (local.get $mn) (i32.lt_s (local.get $t) (local.get $mn))))
    (local.set $t (i32x4.extract_lane 3 (local.get $mnv)))
    (local.set $mn (select (local.get $t) (local.get $mn) (i32.lt_s (local.get $t) (local.get $mn))))
    (i32.store (i32.const 0) (local.get $mn))
    (local.get $im)))
