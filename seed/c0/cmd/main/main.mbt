fn main {
  let args = @env.args()
  let mut source = ""
  if args.length() >= 3 && args[1] == "--join" {
    // Linux limits one argv string to 128 KiB.  The Python driver splits a
    // large source into smaller UTF-8-safe chunks and passes them after
    // --join, so Stage1 can compile a self-hosting source larger than that.
    for i = 2; i < args.length(); i = i + 1 {
      source = source + args[i]
    }
  } else if args.length() >= 2 {
    source = args[1]
  } else {
    println("ERR:byte 0: missing source argument")
    @env.exit(1)
  }
  match @c0.compile(source) {
    Ok(bytes) => println(@c0.to_hex(bytes))
    Err(msg) => {
      println("ERR:" + msg)
      @env.exit(1)
    }
  }
}
