//! Minimal Rust execution-node daemon skeleton (ADR-0001).
//! Enforces ExecutionGrant -> OCI/gVisor runtime policy mapping without ever
//! accepting full Membership or Access Session credentials.

fn main() {
    println!("duomit-sandboxd: OCI ExecutionGrant policy enforcer ready (skeleton)");
}
