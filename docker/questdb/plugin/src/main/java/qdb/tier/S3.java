package qdb.tier;

import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URI;
import java.net.URLEncoder;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.StandardCopyOption;
import java.security.MessageDigest;
import java.time.ZoneOffset;
import java.time.ZonedDateTime;
import java.time.format.DateTimeFormatter;
import java.util.ArrayList;
import java.util.HexFormat;
import java.util.List;
import java.util.Map;
import java.util.TreeMap;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * The few S3 calls cold storage needs, signed with AWS Signature V4, over java.base only
 * (QuestDB's runtime has no java.net.http). Path-style addressing, so it works with AWS, MinIO,
 * Ceph/RGW, R2, GCS (interoperability keys) and rclone's S3 server alike.
 */
final class S3 {
    static final String EMPTY_SHA = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855";
    private static final DateTimeFormatter AMZ = DateTimeFormatter.ofPattern("yyyyMMdd'T'HHmmss'Z'");
    private final String endpoint; // scheme://host[:port]
    private final String bucket;
    private final String region;
    private final String accessKey;
    private final String secretKey;
    private final int timeoutMs;

    S3(String endpoint, String bucket, String region, String accessKey, String secretKey, int timeoutMs) {
        this.endpoint = endpoint.replaceAll("/+$", "");
        this.bucket = bucket;
        this.region = region;
        this.accessKey = accessKey;
        this.secretKey = secretKey;
        this.timeoutMs = timeoutMs;
    }

    static final class Response {
        final int status;
        final byte[] body;
        final String etag;
        final long length;

        Response(int status, byte[] body, String etag, long length) {
            this.status = status;
            this.body = body;
            this.etag = etag;
            this.length = length;
        }

        String text() {
            return body == null ? "" : new String(body, StandardCharsets.UTF_8);
        }

        boolean ok() {
            return status >= 200 && status < 300;
        }
    }

    static final class S3Exception extends IOException {
        final int status;

        S3Exception(int status, String message) {
            super(message);
            this.status = status;
        }
    }

    // ------------------------------------------------------------------ operations

    /** Object bytes, or null if absent. */
    Response get(String key) throws IOException {
        Response r = call("GET", key, Map.of(), Map.of(), null, null, EMPTY_SHA);
        if (r.status == 404) {
            return null;
        }
        check(r, "GET " + key);
        return r;
    }

    /** Size, or -1 if absent. */
    long head(String key) throws IOException {
        Response r = call("HEAD", key, Map.of(), Map.of(), null, null, EMPTY_SHA);
        if (r.status == 404) {
            return -1;
        }
        check(r, "HEAD " + key);
        return r.length;
    }

    /**
     * Put bytes. {@code createOnly}: send {@code If-None-Match: *} (fail if the object exists);
     * else {@code ifMatch} non-null: send {@code If-Match: <etag>} (replace only that version);
     * else unconditional. Returns the new ETag; throws {@link S3Exception} with status 412 (some
     * stores 409) when the condition failed. Stores that ignore the headers never fail it.
     */
    String put(String key, byte[] data, String contentType, String ifMatch, boolean createOnly) throws IOException {
        TreeMap<String, String> h = new TreeMap<>();
        h.put("content-type", contentType);
        if (createOnly) {
            h.put("if-none-match", "*");
        } else if (ifMatch != null) {
            h.put("if-match", ifMatch);
        }
        Response r = call("PUT", key, Map.of(), h, data, null, sha256Hex(data));
        check(r, "PUT " + key);
        return r.etag;
    }

    /** Put a file (streamed). The caller passes its SHA-256 (it already has it). */
    String putFile(String key, Path file, String sha256Hex) throws IOException {
        TreeMap<String, String> h = new TreeMap<>();
        h.put("content-type", "application/octet-stream");
        Response r = call("PUT", key, Map.of(), h, null, file, sha256Hex);
        check(r, "PUT " + key);
        return r.etag;
    }

    /** Download to a file (atomically renamed into place). */
    void getFile(String key, Path dest) throws IOException {
        HttpURLConnection c = open("GET", key, Map.of(), new TreeMap<>(), EMPTY_SHA);
        int st = c.getResponseCode();
        if (st / 100 != 2) {
            throw new S3Exception(st, "GET " + key + ": HTTP " + st + " " + readAll(c.getErrorStream()));
        }
        Path tmp = dest.resolveSibling(dest.getFileName() + ".part");
        try (InputStream in = c.getInputStream()) {
            Files.copy(in, tmp, StandardCopyOption.REPLACE_EXISTING);
        }
        Files.move(tmp, dest, StandardCopyOption.REPLACE_EXISTING, StandardCopyOption.ATOMIC_MOVE);
    }

    void delete(String key) throws IOException {
        Response r = call("DELETE", key, Map.of(), Map.of(), null, null, EMPTY_SHA);
        if (r.status != 404) {
            check(r, "DELETE " + key);
        }
    }

    /** Keys under a prefix (all pages). */
    List<String> list(String prefix) throws IOException {
        List<String> out = new ArrayList<>();
        String token = null;
        Pattern keyP = Pattern.compile("<Key>(.*?)</Key>");
        Pattern nextP = Pattern.compile("<NextContinuationToken>(.*?)</NextContinuationToken>");
        do {
            TreeMap<String, String> q = new TreeMap<>();
            q.put("list-type", "2");
            q.put("prefix", prefix);
            if (token != null) {
                q.put("continuation-token", token);
            }
            Response r = call("GET", "", q, Map.of(), null, null, EMPTY_SHA);
            check(r, "LIST " + prefix);
            String xml = r.text();
            Matcher m = keyP.matcher(xml);
            while (m.find()) {
                out.add(xmlUnescape(m.group(1)));
            }
            Matcher n = nextP.matcher(xml);
            token = xml.contains("<IsTruncated>true</IsTruncated>") && n.find() ? xmlUnescape(n.group(1)) : null;
        } while (token != null);
        return out;
    }

    // ------------------------------------------------------------------ signing / transport

    private static void check(Response r, String what) throws S3Exception {
        if (!r.ok()) {
            String msg = r.text();
            Matcher m = Pattern.compile("<Message>(.*?)</Message>").matcher(msg);
            throw new S3Exception(r.status, what + ": HTTP " + r.status + (m.find() ? " " + m.group(1) : ""));
        }
    }

    private Response call(String method, String key, Map<String, String> query, Map<String, String> headers,
                          byte[] body, Path file, String payloadSha) throws IOException {
        HttpURLConnection c = open(method, key, query, new TreeMap<>(headers), payloadSha);
        if (body != null || file != null) {
            c.setDoOutput(true);
            long len = body != null ? body.length : Files.size(file);
            c.setFixedLengthStreamingMode(len);
            try (OutputStream os = c.getOutputStream()) {
                if (body != null) {
                    os.write(body);
                } else {
                    Files.copy(file, os);
                }
            }
        }
        int st = c.getResponseCode();
        byte[] resp;
        if (method.equals("HEAD")) {
            resp = new byte[0];
        } else {
            InputStream in = st >= 400 ? c.getErrorStream() : c.getInputStream();
            resp = in == null ? new byte[0] : readAllBytes(in);
        }
        String etag = c.getHeaderField("ETag");
        long len = c.getContentLengthLong();
        c.disconnect();
        return new Response(st, resp, etag, len);
    }

    private HttpURLConnection open(String method, String key, Map<String, String> query, TreeMap<String, String> headers,
                                   String payloadSha) throws IOException {
        URI base = URI.create(endpoint);
        String path = "/" + bucket + (key.isEmpty() ? "/" : "/" + encodePath(key));
        StringBuilder qs = new StringBuilder();
        for (Map.Entry<String, String> e : new TreeMap<>(query).entrySet()) {
            if (qs.length() > 0) {
                qs.append('&');
            }
            qs.append(enc(e.getKey())).append('=').append(enc(e.getValue()));
        }
        String host = base.getHost() + (base.getPort() > 0 ? ":" + base.getPort() : "");
        String amzDate = ZonedDateTime.now(ZoneOffset.UTC).format(AMZ);
        String day = amzDate.substring(0, 8);
        headers.put("host", host);
        headers.put("x-amz-date", amzDate);
        headers.put("x-amz-content-sha256", payloadSha);
        StringBuilder canonHeaders = new StringBuilder();
        StringBuilder signed = new StringBuilder();
        for (Map.Entry<String, String> e : headers.entrySet()) {
            canonHeaders.append(e.getKey()).append(':').append(e.getValue().trim()).append('\n');
            if (signed.length() > 0) {
                signed.append(';');
            }
            signed.append(e.getKey());
        }
        String canonical = method + "\n" + path + "\n" + qs + "\n" + canonHeaders + "\n" + signed + "\n" + payloadSha;
        String scope = day + "/" + region + "/s3/aws4_request";
        String toSign = "AWS4-HMAC-SHA256\n" + amzDate + "\n" + scope + "\n" + sha256Hex(canonical.getBytes(StandardCharsets.UTF_8));
        byte[] k = hmac(("AWS4" + secretKey).getBytes(StandardCharsets.UTF_8), day);
        k = hmac(k, region);
        k = hmac(k, "s3");
        k = hmac(k, "aws4_request");
        String sig = HexFormat.of().formatHex(hmac(k, toSign));
        String url = base.getScheme() + "://" + host + path + (qs.length() > 0 ? "?" + qs : "");
        HttpURLConnection c = (HttpURLConnection) URI.create(url).toURL().openConnection();
        c.setRequestMethod(method);
        c.setConnectTimeout(timeoutMs);
        c.setReadTimeout(timeoutMs);
        c.setUseCaches(false);
        for (Map.Entry<String, String> e : headers.entrySet()) {
            if (!e.getKey().equals("host")) {
                c.setRequestProperty(e.getKey(), e.getValue());
            }
        }
        c.setRequestProperty("Authorization", "AWS4-HMAC-SHA256 Credential=" + accessKey + "/" + scope
                + ", SignedHeaders=" + signed + ", Signature=" + sig);
        return c;
    }

    private static String enc(String s) {
        return URLEncoder.encode(s, StandardCharsets.UTF_8).replace("+", "%20").replace("*", "%2A").replace("%7E", "~");
    }

    private static String encodePath(String key) {
        StringBuilder b = new StringBuilder();
        for (String part : key.split("/", -1)) {
            if (b.length() > 0) {
                b.append('/');
            }
            b.append(enc(part));
        }
        return b.toString();
    }

    private static String xmlUnescape(String s) {
        return s.replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", "\"").replace("&apos;", "'").replace("&amp;", "&");
    }

    static byte[] hmac(byte[] key, String data) {
        try {
            Mac m = Mac.getInstance("HmacSHA256");
            m.init(new SecretKeySpec(key, "HmacSHA256"));
            return m.doFinal(data.getBytes(StandardCharsets.UTF_8));
        } catch (Exception e) {
            throw new IllegalStateException(e);
        }
    }

    static String sha256Hex(byte[] data) {
        try {
            return HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(data));
        } catch (Exception e) {
            throw new IllegalStateException(e);
        }
    }

    static String sha256Hex(Path file) throws IOException {
        try (InputStream in = Files.newInputStream(file)) {
            MessageDigest md = MessageDigest.getInstance("SHA-256");
            byte[] buf = new byte[1 << 16];
            int n;
            while ((n = in.read(buf)) > 0) {
                md.update(buf, 0, n);
            }
            return HexFormat.of().formatHex(md.digest());
        } catch (java.security.NoSuchAlgorithmException e) {
            throw new IllegalStateException(e);
        }
    }

    private static byte[] readAllBytes(InputStream in) throws IOException {
        try (in) {
            ByteArrayOutputStream b = new ByteArrayOutputStream();
            in.transferTo(b);
            return b.toByteArray();
        }
    }

    private static String readAll(InputStream in) throws IOException {
        return in == null ? "" : new String(readAllBytes(in), StandardCharsets.UTF_8);
    }
}
