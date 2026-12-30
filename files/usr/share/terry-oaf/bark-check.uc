// Exercise only the validator's URL expression. Never load the controller,
// configuration, credentials or an HTTP client.
import { readfile } from 'fs';
let text = readfile(ARGV[0]) || '';
let parts = split(text, "function validate_bark_settings(");
let body = length(parts) == 2 ? split(parts[1], "\n}")[0] : "";
let m = match(body, /match\(server, \/(.+)\/\);/);
if (!m || length(m[1]) > 256) { print("unknown"); exit(0); }
let re = regexp(m[1]);
let normal = !!match("https://abc.example.org/notify", re);
let lower = !!match("https://news.example.org/notify", re);
let space = !!match("https://a b.example.org", re);
let auth = !!match("https://name@example.org", re);
print(normal && lower && !space && !auth ? "ok" : normal && !lower ? "broken" : "unknown");
