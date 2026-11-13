package com.hearth.app

import android.content.Context
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.net.HttpURLConnection
import java.net.URL

/**
 * GitHub에서 업데이트 받기 (Five Ways의 🔔 업데이트와 같은 생각).
 * - 화면: 저장소 main의 ui/mobile.html이 바뀌면 받아서 앱 폴더(files/ui/mobile.html)에 둔다 → APK를 다시 깔 필요 없음.
 *   다음에 화면을 열 때(또는 [지금 적용]) 그 파일을 쓴다. 받은 게 없으면 APK에 든 화면.
 * - 앱(APK): 릴리스 태그 android-vX.Y에 Hearth.apk가 있고 지금 버전보다 높으면 받아서 설치 화면을 연다.
 * 비공개 저장소라 읽기 전용 GitHub 토큰이 필요하다(앱 '연결' 탭에서 넣는다, 이 휴대폰 앱 저장소에만 둔다).
 */
class UpdateManager(private val ctx: Context) {
    companion object {
        const val REPO = "inpusanstation-code/hearth"
        const val BRANCH = "main"
        const val UI_PATH = "ui/mobile.html"
        private const val API = "https://api.github.com/repos/$REPO"
    }

    private val prefs = ctx.getSharedPreferences("hearth_update", Context.MODE_PRIVATE)
    val uiFile = File(ctx.filesDir, "ui/mobile.html")

    var token: String
        get() = prefs.getString("gh_token", "") ?: ""
        set(v) { prefs.edit().putString("gh_token", v.trim()).apply() }

    /** 지금 쓰는 화면이 어느 커밋 것인가: 받은 화면이면 그 커밋, 아니면 APK를 만든 커밋 */
    fun uiSha(): String = if (uiFile.exists()) prefs.getString("ui_sha", "") ?: "" else bundledCommit()
    fun uiSource(): String = if (uiFile.exists()) "github" else "apk"
    fun bundledCommit(): String = try {
        ctx.assets.open("ui/BUILD_COMMIT").bufferedReader().readText().trim()
    } catch (e: Exception) { "" }

    /** 지금 띄울 화면 HTML */
    fun uiHtml(): ByteArray = if (uiFile.exists()) uiFile.readBytes() else ctx.assets.open("ui/mobile.html").readBytes()

    fun lastCheck(): Long = prefs.getLong("last_check", 0)
    fun pending(): JSONObject = try { JSONObject(prefs.getString("pending", "{}")!!) } catch (e: Exception) { JSONObject() }

    private fun open(url: String, accept: String = "application/vnd.github+json", follow: Boolean = true): HttpURLConnection {
        val c = URL(url).openConnection() as HttpURLConnection
        c.connectTimeout = 10000
        c.readTimeout = 30000
        c.instanceFollowRedirects = follow
        c.setRequestProperty("Accept", accept)
        c.setRequestProperty("X-GitHub-Api-Version", "2022-11-28")
        c.setRequestProperty("User-Agent", "Hearth-Android")
        if (token.isNotEmpty()) c.setRequestProperty("Authorization", "Bearer $token")
        return c
    }

    private fun get(url: String, accept: String = "application/vnd.github+json"): String {
        val c = open(url, accept)
        val code = c.responseCode
        if (code == 401 || code == 403 || code == 404) {
            throw Exception(if (token.isEmpty()) "GitHub 토큰을 넣어야 업데이트를 받을 수 있습니다(비공개 저장소)."
                            else "GitHub에서 읽지 못했습니다($code) — 토큰이 맞는지, hearth 저장소 읽기 권한이 있는지 확인하세요.")
        }
        if (code >= 400) throw Exception("GitHub 응답 오류 $code")
        return c.inputStream.bufferedReader().use { it.readText() }
    }

    /**
     * 확인하고 새 화면은 바로 받아 둔다. 결과:
     * {ui:{current, latest, updated, msg, date}, apk:{current, latest, available, notes}, error, checked}
     */
    fun check(): JSONObject {
        val out = JSONObject()
        val now = System.currentTimeMillis()
        try {
            // 화면: ui/mobile.html을 마지막으로 바꾼 커밋
            val commits = JSONArray(get("$API/commits?path=$UI_PATH&sha=$BRANCH&per_page=1"))
            val ui = JSONObject().put("current", uiSha().take(7)).put("source", uiSource())
            if (commits.length() > 0) {
                val c = commits.getJSONObject(0)
                val sha = c.getString("sha")
                ui.put("latest", sha.take(7))
                    .put("msg", c.getJSONObject("commit").getString("message").lineSequence().first())
                    .put("date", c.getJSONObject("commit").getJSONObject("committer").getString("date"))
                if (sha != prefs.getString("seen_ui_sha", "")) {
                    // 커밋이 바뀌었으면 내용을 받아 지금 화면과 비교(같으면 그냥 기록만)
                    val html = get("$API/contents/$UI_PATH?ref=$sha", "application/vnd.github.raw")
                    val changed = !html.toByteArray().contentEquals(uiHtml())
                    if (changed && html.contains("<html") && html.contains("Hearth")) {
                        uiFile.parentFile?.mkdirs()
                        val tmp = File(uiFile.path + ".part")
                        tmp.writeText(html)
                        tmp.renameTo(uiFile)
                        prefs.edit().putString("ui_sha", sha).apply()
                        ui.put("updated", true)
                    }
                    prefs.edit().putString("seen_ui_sha", sha).apply()
                }
            }
            out.put("ui", ui)

            // 앱: android-vX.Y 릴리스 중 가장 높은 버전
            val rels = JSONArray(get("$API/releases?per_page=20"))
            val apk = JSONObject().put("current", BuildConfig.VERSION_NAME)
            var best: JSONObject? = null
            var bestVer = listOf<Int>()
            for (i in 0 until rels.length()) {
                val r = rels.getJSONObject(i)
                if (r.optBoolean("draft")) continue
                val tag = r.optString("tag_name")
                if (!tag.startsWith("android-v")) continue
                val ver = parseVer(tag.removePrefix("android-v"))
                val assets = r.optJSONArray("assets") ?: continue
                val asset = (0 until assets.length()).map { assets.getJSONObject(it) }
                    .firstOrNull { it.optString("name").endsWith(".apk") } ?: continue
                if (best == null || cmp(ver, bestVer) > 0) {
                    bestVer = ver
                    best = JSONObject().put("latest", tag.removePrefix("android-v"))
                        .put("notes", r.optString("body").take(1500))
                        .put("asset_url", asset.getString("url"))
                        .put("size", asset.optLong("size"))
                }
            }
            if (best != null) {
                apk.put("latest", best.getString("latest")).put("notes", best.getString("notes"))
                if (cmp(bestVer, parseVer(BuildConfig.VERSION_NAME)) > 0) {
                    apk.put("available", true)
                    prefs.edit().putString("pending", best.toString()).apply()
                } else prefs.edit().remove("pending").apply()
            }
            out.put("apk", apk)
        } catch (e: Exception) {
            out.put("error", e.message ?: e.toString())
        }
        prefs.edit().putLong("last_check", now).apply()
        out.put("checked", now)
        return out
    }

    /** 새 APK를 받아 캐시에 둔다. 진행률은 onProgress(0~100) */
    fun downloadApk(onProgress: (Int) -> Unit): File {
        val p = pending()
        val url = p.optString("asset_url")
        if (url.isEmpty()) throw Exception("받을 새 버전이 없습니다.")
        // 자산 URL은 저장 공간(S3)으로 넘긴다 — 토큰을 그쪽까지 들고 가지 않게 넘김은 직접 따라간다
        var c = open(url, "application/octet-stream", follow = false)
        var code = c.responseCode
        if (code in 300..399) {
            val loc = c.getHeaderField("Location")
            c = URL(loc).openConnection() as HttpURLConnection
            c.connectTimeout = 10000
            c.readTimeout = 60000
            code = c.responseCode
        }
        if (code >= 400) throw Exception("APK를 받지 못했습니다($code)")
        val total = c.contentLengthLong.takeIf { it > 0 } ?: p.optLong("size")
        val dir = File(ctx.cacheDir, "apk").apply { mkdirs() }
        val out = File(dir, "Hearth.apk")
        c.inputStream.use { i ->
            out.outputStream().use { o ->
                val buf = ByteArray(64 * 1024)
                var done = 0L
                var last = -1
                while (true) {
                    val n = i.read(buf)
                    if (n < 0) break
                    o.write(buf, 0, n)
                    done += n
                    if (total > 0) {
                        val pct = (done * 100 / total).toInt()
                        if (pct != last) { last = pct; onProgress(pct) }
                    }
                }
            }
        }
        return out
    }

    /** 받은 화면을 지우고 APK에 든 화면으로 */
    fun resetUi() {
        uiFile.delete()
        prefs.edit().remove("ui_sha").remove("seen_ui_sha").apply()
    }

    private fun parseVer(s: String): List<Int> = s.split(".").map { it.filter(Char::isDigit).toIntOrNull() ?: 0 }
    private fun cmp(a: List<Int>, b: List<Int>): Int {
        for (i in 0 until maxOf(a.size, b.size)) {
            val d = (a.getOrNull(i) ?: 0) - (b.getOrNull(i) ?: 0)
            if (d != 0) return d
        }
        return 0
    }
}
