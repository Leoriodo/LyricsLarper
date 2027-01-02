/*! Gives the program its icon and name in Windows. */

fn main() {
    println!("cargo:rerun-if-changed=assets/icon.ico");
    let mut r = winresource::WindowsResource::new();
    r.set_icon("assets/icon.ico");
    r.set("ProductName", "LyricsLarper");
    r.set("FileDescription", "LyricsLarper");
    if let Err(e) = r.compile() {
        // the app also runs without an icon
        println!("cargo:warning=no icon in the program file: {e}");
    }
}
