package qdb.acl;

import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.KeyFactory;
import java.security.MessageDigest;
import java.security.PublicKey;
import java.security.Signature;
import java.security.spec.X509EncodedKeySpec;
import java.util.ArrayList;
import java.util.Base64;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * Verifies compact JWS tokens (HS256 or RS256) and returns their claims. No dependencies:
 * JDK crypto plus a tiny JSON reader for the flat claim sets identity providers issue.
 */
public final class Jwt {
    private static final Base64.Decoder B64 = Base64.getUrlDecoder();
    private final AclConfig cfg;
    private final byte[] hsKey;
    private final PublicKey rsKey;

    public Jwt(AclConfig cfg) {
        this.cfg = cfg;
        this.hsKey = cfg.hs256Secret == null ? null : cfg.hs256Secret.getBytes(StandardCharsets.UTF_8);
        this.rsKey = cfg.rs256PublicKeyFile == null ? null : loadRsa(cfg.rs256PublicKeyFile);
    }

    public record Claims(String principal, List<String> groups, long expSeconds) {
    }

    /** @return claims, or null when the token is malformed, unsigned by a configured key, expired or for someone else */
    public Claims verify(String token) {
        try {
            int d1 = token.indexOf('.');
            int d2 = token.indexOf('.', d1 + 1);
            if (d1 <= 0 || d2 <= d1 || token.indexOf('.', d2 + 1) >= 0) {
                return null;
            }
            Map<String, Object> header = Json.object(new String(B64.decode(token.substring(0, d1)), StandardCharsets.UTF_8));
            byte[] signed = token.substring(0, d2).getBytes(StandardCharsets.US_ASCII);
            byte[] sig = B64.decode(token.substring(d2 + 1));
            String alg = String.valueOf(header.get("alg"));
            boolean ok;
            if ("HS256".equals(alg) && hsKey != null) {
                Mac mac = Mac.getInstance("HmacSHA256");
                mac.init(new SecretKeySpec(hsKey, "HmacSHA256"));
                ok = MessageDigest.isEqual(mac.doFinal(signed), sig);
            } else if ("RS256".equals(alg) && rsKey != null) {
                Signature s = Signature.getInstance("SHA256withRSA");
                s.initVerify(rsKey);
                s.update(signed);
                ok = s.verify(sig);
            } else {
                return null; // includes alg=none
            }
            if (!ok) {
                return null;
            }
            Map<String, Object> c = Json.object(new String(B64.decode(token.substring(d1 + 1, d2)), StandardCharsets.UTF_8));
            long now = System.currentTimeMillis() / 1000;
            long exp = num(c.get("exp"), -1);
            if (exp < 0 || now >= exp + 30) {
                return null; // an expiry is mandatory; 30 s clock skew
            }
            if (num(c.get("nbf"), 0) > now + 30) {
                return null;
            }
            if (cfg.issuer != null && !cfg.issuer.equals(c.get("iss"))) {
                return null;
            }
            if (cfg.audience != null) {
                Object aud = c.get("aud");
                boolean match = aud instanceof List<?> l ? l.contains(cfg.audience) : cfg.audience.equals(aud);
                if (!match) {
                    return null;
                }
            }
            Object p = c.get(cfg.principalClaim);
            if (!(p instanceof String principal) || principal.isEmpty()) {
                return null;
            }
            List<String> groups = new ArrayList<>();
            Object g = c.get(cfg.groupsClaim);
            if (g instanceof List<?> l) {
                for (Object o : l) {
                    if (o instanceof String s && !s.isEmpty()) {
                        groups.add(s);
                    }
                }
            } else if (g instanceof String s) {
                for (String part : s.split("[\\s,]+")) {
                    if (!part.isEmpty()) {
                        groups.add(part);
                    }
                }
            }
            return new Claims(principal, groups, exp);
        } catch (Exception e) {
            return null;
        }
    }

    private static long num(Object o, long def) {
        return o instanceof Number n ? n.longValue() : def;
    }

    private static PublicKey loadRsa(String file) {
        try {
            String pem = Files.readString(Path.of(file), StandardCharsets.US_ASCII)
                    .replaceAll("-----[A-Z ]+-----", "").replaceAll("\\s", "");
            return KeyFactory.getInstance("RSA").generatePublic(new X509EncodedKeySpec(Base64.getDecoder().decode(pem)));
        } catch (Exception e) {
            throw new IllegalStateException("cannot load RS256 public key " + file, e);
        }
    }

    /** Minimal JSON reader: objects, arrays, strings, numbers, booleans, null. */
    static final class Json {
        private final String s;
        private int i;

        private Json(String s) {
            this.s = s;
        }

        @SuppressWarnings("unchecked")
        static Map<String, Object> object(String text) {
            Json j = new Json(text);
            Object v = j.value();
            j.ws();
            if (j.i != text.length() || !(v instanceof Map)) {
                throw new IllegalArgumentException("not a JSON object");
            }
            return (Map<String, Object>) v;
        }

        private void ws() {
            while (i < s.length() && Character.isWhitespace(s.charAt(i))) {
                i++;
            }
        }

        private Object value() {
            ws();
            char ch = s.charAt(i);
            switch (ch) {
                case '{': {
                    i++;
                    Map<String, Object> m = new LinkedHashMap<>();
                    ws();
                    if (s.charAt(i) == '}') {
                        i++;
                        return m;
                    }
                    while (true) {
                        ws();
                        String k = string();
                        ws();
                        expect(':');
                        m.put(k, value());
                        ws();
                        if (s.charAt(i) == ',') {
                            i++;
                            continue;
                        }
                        expect('}');
                        return m;
                    }
                }
                case '[': {
                    i++;
                    List<Object> l = new ArrayList<>();
                    ws();
                    if (s.charAt(i) == ']') {
                        i++;
                        return l;
                    }
                    while (true) {
                        l.add(value());
                        ws();
                        if (s.charAt(i) == ',') {
                            i++;
                            continue;
                        }
                        expect(']');
                        return l;
                    }
                }
                case '"':
                    return string();
                case 't':
                    lit("true");
                    return Boolean.TRUE;
                case 'f':
                    lit("false");
                    return Boolean.FALSE;
                case 'n':
                    lit("null");
                    return null;
                default: {
                    int st = i;
                    while (i < s.length() && "+-0123456789.eE".indexOf(s.charAt(i)) >= 0) {
                        i++;
                    }
                    String n = s.substring(st, i);
                    if (n.isEmpty()) {
                        throw new IllegalArgumentException("bad JSON at " + st);
                    }
                    return n.contains(".") || n.contains("e") || n.contains("E") ? (Object) Double.parseDouble(n) : (Object) Long.parseLong(n);
                }
            }
        }

        private void lit(String w) {
            if (!s.startsWith(w, i)) {
                throw new IllegalArgumentException("bad JSON at " + i);
            }
            i += w.length();
        }

        private void expect(char c) {
            if (s.charAt(i) != c) {
                throw new IllegalArgumentException("expected '" + c + "' at " + i);
            }
            i++;
        }

        private String string() {
            expect('"');
            StringBuilder b = new StringBuilder();
            while (true) {
                char c = s.charAt(i++);
                if (c == '"') {
                    return b.toString();
                }
                if (c == '\\') {
                    char e = s.charAt(i++);
                    switch (e) {
                        case 'n' -> b.append('\n');
                        case 't' -> b.append('\t');
                        case 'r' -> b.append('\r');
                        case 'b' -> b.append('\b');
                        case 'f' -> b.append('\f');
                        case 'u' -> {
                            b.append((char) Integer.parseInt(s.substring(i, i + 4), 16));
                            i += 4;
                        }
                        default -> b.append(e);
                    }
                } else {
                    b.append(c);
                }
            }
        }
    }
}
