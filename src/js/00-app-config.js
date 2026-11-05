// ══════════════════════════════════════════════
// APP CONFIG — everything that differs from one customer's deployment to the
// next. build.py fills the object below from customers/<name>.json; what is
// written here is only how the file looks before a build and is never read at
// runtime.
//
// This sorts before 00-core.js on purpose: everything else reads from it.
// To add a per-customer setting: add it to validate_config() in build.py, then
// read it from here. Never hardcode a company's name, email, Firebase project,
// branch list or product taxonomy anywhere else in src/.
// ══════════════════════════════════════════════
const APP_CONFIG = /*BUILD:APP_CONFIG*/{};
