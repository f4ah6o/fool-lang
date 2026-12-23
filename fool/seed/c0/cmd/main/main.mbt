fn main {
  let args = @env.args()
  if args.length() < 2 {
    println("ERR:byte 0: missing source argument")
    @env.exit(1)
  }
  let source = args[1]
  match @c0.compile(source) {
    Ok(bytes) => println(@c0.to_hex(bytes))
    Err(msg) => {
      println("ERR:" + msg)
      @env.exit(1)
    }
  }
}
