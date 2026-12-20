package qdb.acl;

import qdb.util.Json;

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
import java.util.List;
import java.util.Map;

/**
 * Verifies compact JWS tokens (HS256 or RS256) and returns their claims. No dependencies:
 * JDK crypto plus {@link Json} for the flat claim sets identity providers issue.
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
            Map<String, Object> header = Json.obj(new String(B64.decode(token.substring(0, d1)), StandardCharsets.UTF_8));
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
            Map<String, Object> c = Json.obj(new String(B64.decode(token.substring(d1 + 1, d2)), StandardCharsets.UTF_8));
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
}
