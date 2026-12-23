(module
  (type (;0;) (func (param i32) (result i32)))
  (func (;0;) (type 0) (param i32) (result i32)
    i32.const 1
    local.get 0
    i32.const 2
    i32.mul
    i32.add)
  (memory (;0;) 1)
  (export "f" (func 0))
  (export "memory" (memory 0)))
