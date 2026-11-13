package com.hearth.app

import android.annotation.SuppressLint
import android.app.Activity
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import android.view.WindowInsets
import android.view.WindowInsetsController
import android.webkit.JavascriptInterface
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import androidx.core.content.FileProvider
import com.google.zxing.integration.android.IntentIntegrator
import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayInputStream
import java.net.HttpURLConnection
import java.net.URL

/**
 * Hearth 안드로이드 앱 — PC의 Hearth(설정 → 📱 휴대폰 연결)에 붙는 WebView.
 * - 화면은 PC 주소의 /m 을 열되, 그 한 장(mobile.html)은 앱이 가진 것(GitHub에서 받은 최신, 없으면 APK에 든 것)으로 바꿔 보여 준다.
 *   그래서 화면 업데이트는 PC가 아니라 GitHub에서 바로 온다. API(/api/…)는 그대로 PC로 간다(같은 주소라 CORS 필요 없음).
 * - PC 주소는 여러 개(같은 Wi-Fi·Tailscale)를 기억해 두고, 켤 때·닿지 않을 때 닿는 주소를 찾아간다.
 * - 화면의 저장(연결 토큰·대화·메모 초안)은 브라우저 저장소가 아니라 앱에 둔다(AndroidApp.getItem) — 주소가 바뀌어도 다시 짝짓지 않게.
 */
class MainActivity : Activity() {
    private lateinit var web: WebView
    private lateinit var updates: UpdateManager
    private val pcPrefs by lazy { getSharedPreferences("hearth_pc", MODE_PRIVATE) }
    private val store by lazy { getSharedPreferences("hearth_web", MODE_PRIVATE) }
    @Volatile private var current = ""          // 지금 연 PC "host:port"
    @Volatile private var probing = false
    private var lastProbe = 0L
    private var fileCallback: ValueCallback<Array<Uri>>? = null

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        updates = UpdateManager(this)
        // 새 APK를 깔았으면 예전에 받아 둔 화면은 버린다(APK에 든 화면이 더 새것일 수 있다)
        val ver = BuildConfig.VERSION_CODE
        if (pcPrefs.getInt("apk_version", -1) != ver) {
            updates.resetUi()
            pcPrefs.edit().putInt("apk_version", ver).apply()
        }

        web = WebView(this)
        web.setBackgroundColor(BG)
        val root = FrameLayout(this)
        root.setBackgroundColor(BG)
        root.addView(web, FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT))
        setContentView(root)
        // 안드로이드 15부터 상태 표시줄·내비게이션 막대 밑까지 그려진다 → 바깥 틀에 그만큼 여백(키보드가 오르면 키보드 위까지)
        root.setOnApplyWindowInsetsListener { v, insets ->
            if (Build.VERSION.SDK_INT >= 30) {
                val bars = insets.getInsets(WindowInsets.Type.systemBars() or WindowInsets.Type.displayCutout())
                val ime = insets.getInsets(WindowInsets.Type.ime())
                v.setPadding(bars.left, bars.top, bars.right, maxOf(bars.bottom, ime.bottom))
                WindowInsets.CONSUMED
            } else {
                @Suppress("DEPRECATION")
                v.setPadding(insets.systemWindowInsetLeft, insets.systemWindowInsetTop, insets.systemWindowInsetRight, insets.systemWindowInsetBottom)
                insets
            }
        }
        if (Build.VERSION.SDK_INT >= 30) window.insetsController?.setSystemBarsAppearance(0,
            WindowInsetsController.APPEARANCE_LIGHT_STATUS_BARS or WindowInsetsController.APPEARANCE_LIGHT_NAVIGATION_BARS)

        web.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            allowFileAccess = false
            textZoom = 100
        }
        web.addJavascriptInterface(Bridge(), "AndroidApp")
        web.webViewClient = object : WebViewClient() {
            override fun shouldInterceptRequest(view: WebView, request: WebResourceRequest): WebResourceResponse? {
                val u = request.url
                if (request.method == "GET" && hostPort(u) == current && (u.path == "/m" || u.path == "/m/")) {
                    // 화면 한 장은 앱이 가진 최신판으로(GitHub 업데이트)
                    return WebResourceResponse("text/html", "utf-8", 200, "OK",
                        mapOf("Cache-Control" to "no-store"), ByteArrayInputStream(updates.uiHtml()))
                }
                return null
            }

            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                val u = request.url
                if (hostPort(u) == current && (u.path ?: "").startsWith("/m")) return false
                if (u.scheme == "http" || u.scheme == "https") startActivity(Intent(Intent.ACTION_VIEW, u))   // 원본 PDF·바깥 링크
                return true
            }

            override fun onPageFinished(view: WebView, url: String) {
                if (url.contains("/m")) checkUpdates(false)
            }
        }
        web.webChromeClient = object : WebChromeClient() {
            override fun onShowFileChooser(view: WebView, cb: ValueCallback<Array<Uri>>, params: FileChooserParams): Boolean {
                fileCallback?.onReceiveValue(null)
                fileCallback = cb
                val pick = Intent(Intent.ACTION_GET_CONTENT).apply {
                    addCategory(Intent.CATEGORY_OPENABLE)
                    type = "*/*"
                    putExtra(Intent.EXTRA_ALLOW_MULTIPLE, params.mode == FileChooserParams.MODE_OPEN_MULTIPLE)
                }
                startActivityForResult(Intent.createChooser(pick, "PC로 보낼 파일"), PICK)
                return true
            }
        }
        showLocal(page("PC의 Hearth를 찾는 중…", "<div class='sp'></div>"))
        probe(force = true)
    }

    override fun onResume() {
        super.onResume()
        if (::web.isInitialized && current.isNotEmpty()) checkUpdates(false)
    }

    // ---------- PC 주소 ----------
    private fun hostPort(u: Uri): String = if (u.host == null) "" else "${u.host}:${if (u.port > 0) u.port else 80}"

    private fun addresses(): MutableList<String> {
        val arr = try { JSONArray(pcPrefs.getString("addresses", "[]")) } catch (e: Exception) { JSONArray() }
        return (0 until arr.length()).map { arr.getString(it) }.toMutableList()
    }

    private fun saveAddresses(list: List<String>) {
        pcPrefs.edit().putString("addresses", JSONArray(list.distinct().take(8)).toString()).apply()
    }

    private fun ping(hp: String): Boolean = try {
        val c = URL("http://$hp/api/mobile/ping").openConnection() as HttpURLConnection
        c.connectTimeout = 1800
        c.readTimeout = 2500
        c.responseCode == 200 && c.inputStream.bufferedReader().readText().contains("hearth")
    } catch (e: Exception) { false }

    /** 기억한 주소 중 닿는 곳으로. 지금 주소가 닿으면 그대로 둔다 */
    private fun probe(force: Boolean) {
        val now = System.currentTimeMillis()
        if (probing || (!force && now - lastProbe < 8000)) return
        probing = true
        lastProbe = now
        Thread {
            try {
                val list = addresses()
                if (list.isEmpty()) {
                    runOnUiThread { showConnect("") }
                    return@Thread
                }
                if (!force && current.isNotEmpty() && ping(current)) return@Thread
                val found = list.firstOrNull { ping(it) }
                runOnUiThread {
                    if (found == null) {
                        if (force || current.isEmpty()) showOffline(list)
                    } else if (found != current || force) {
                        current = found
                        saveAddresses(listOf(found) + list)   // 닿은 주소를 맨 앞에
                        web.loadUrl("http://$found/m")
                    }
                }
            } finally { probing = false }
        }.start()
    }

    /** QR 글(http://IP:포트/m#pair=코드) 또는 손으로 넣은 주소로 연결 */
    private fun connectTo(text: String) {
        var t = text.trim()
        if (t.isEmpty()) return
        if (!t.startsWith("http://") && !t.startsWith("https://")) t = "http://$t"
        val u = Uri.parse(t)
        if (u.host.isNullOrEmpty()) return showConnect("주소를 알아보지 못했습니다: $text")
        val hp = "${u.host}:${if (u.port > 0) u.port else 8766}"
        val code = Regex("pair=(\\d{6})").find(t)?.groupValues?.get(1)
        showLocal(page("$hp 에 연결하는 중…", "<div class='sp'></div>"))
        Thread {
            val ok = ping(hp)
            runOnUiThread {
                if (!ok) {
                    showConnect("$hp 에 닿지 않습니다 — PC의 Hearth에서 휴대폰 연결이 켜져 있는지, 같은 Wi-Fi(또는 Tailscale)인지 확인하세요.")
                } else {
                    current = hp
                    saveAddresses(listOf(hp) + addresses())
                    web.loadUrl("http://$hp/m" + (if (code != null) "#pair=$code" else ""))
                }
            }
        }.start()
    }

    // ---------- 앱이 직접 그리는 화면(연결 전·PC에 닿지 않을 때) ----------
    private fun showLocal(html: String) = web.loadDataWithBaseURL("https://hearth.local/", html, "text/html", "utf-8", null)

    private fun page(title: String, body: String) = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><style>
body{margin:0;background:#1e1e1e;color:#dadada;font:16px/1.6 sans-serif;padding:40px 22px}
h2{margin:6px 0 4px;text-align:center}.s{color:#9a9a9a;font-size:14px;text-align:center}.logo{font-size:52px;text-align:center}
.card{background:#262626;border:1px solid #363636;border-radius:14px;padding:16px;margin-top:20px}
button{width:100%;padding:13px;border-radius:12px;border:1px solid #363636;background:#303030;color:#dadada;font-size:16px;margin-top:10px}
button.p{background:#8a5cf5;border-color:#8a5cf5;color:#fff;font-weight:600}
input{width:100%;box-sizing:border-box;padding:11px;border-radius:12px;border:1px solid #363636;background:#1e1e1e;color:#dadada;font-size:16px}
.e{color:#fb464c;font-size:14px;margin-top:12px}.h{color:#8a8a8a;font-size:13px;margin-top:10px}
.sp{width:34px;height:34px;margin:24px auto;border:3px solid #333;border-top-color:#8a5cf5;border-radius:50%;animation:r 1s linear infinite}
@keyframes r{to{transform:rotate(360deg)}}</style></head><body>
<div class="logo">🔥</div><h2>Hearth</h2><div class="s">${esc(title)}</div>$body</body></html>"""

    private fun showConnect(error: String) {
        current = ""
        showLocal(page("PC의 Hearth와 연결합니다", """
<div class="card">
<b>1.</b> PC Hearth → ⚙ 설정 → <b>📱 휴대폰 연결</b>을 켜고 [🔑 연결 코드 만들기]<br>
<b>2.</b> 아래 버튼으로 PC 화면의 QR을 찍으세요.
<button class="p" onclick="AndroidApp.scanQr()">📷 QR 찍어 연결</button>
</div>
<div class="card">QR을 못 찍으면 PC 화면에 보이는 주소를 넣으세요
<input id="a" placeholder="예: 192.168.0.10:8766" inputmode="url" autocapitalize="off">
<button onclick="AndroidApp.connect(document.getElementById('a').value)">연결</button>
<div class="h">연결 코드는 다음 화면에서 넣습니다. 휴대폰과 PC가 같은 Wi-Fi이거나 둘 다 Tailscale에 있어야 합니다.</div>
</div>${if (error.isNotEmpty()) "<div class='e'>${esc(error)}</div>" else ""}"""))
    }

    private fun showOffline(list: List<String>) {
        current = ""
        showLocal(page("PC에 닿지 않습니다", """
<div class="card">PC가 켜져 있고 Hearth가 실행 중인지, 휴대폰이 같은 Wi-Fi(밖이라면 Tailscale)에 있는지 확인하세요.
<div class="h">시도한 주소: ${esc(list.joinToString(" · "))}</div>
<button class="p" onclick="AndroidApp.retry()">🔄 다시 시도</button>
<button onclick="AndroidApp.changePc()">다른 주소·PC로 연결</button></div>"""))
    }

    private fun esc(s: String) = s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    // ---------- 업데이트 ----------
    @Volatile private var checking = false

    private fun checkUpdates(force: Boolean) {
        if (checking) return
        if (!force && System.currentTimeMillis() - updates.lastCheck() < 30 * 60 * 1000) {
            val p = updates.pending()   // 확인은 30분에 한 번 — 그사이에는 기억해 둔 새 APK 소식만 다시 알린다
            if (p.has("latest")) toWeb(JSONObject().put("apk", JSONObject().put("available", true)
                .put("latest", p.getString("latest")).put("current", BuildConfig.VERSION_NAME).put("notes", p.optString("notes"))))
            return
        }
        if (!force && updates.token.isEmpty()) return
        checking = true
        Thread {
            try { toWeb(updates.check().put("manual", force)) } finally { checking = false }
        }.start()
    }

    private fun toWeb(info: JSONObject) = runOnUiThread {
        web.evaluateJavascript("window.hearthUpdate && window.hearthUpdate(${info})", null)
    }

    private fun installApk() {
        if (Build.VERSION.SDK_INT >= 26 && !packageManager.canRequestPackageInstalls()) {
            toWeb(JSONObject().put("apkState", "permission"))
            startActivity(Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:$packageName")))
            return
        }
        Thread {
            try {
                val f = updates.downloadApk { pct -> toWeb(JSONObject().put("apkState", "downloading").put("percent", pct)) }
                toWeb(JSONObject().put("apkState", "installing"))
                val uri = FileProvider.getUriForFile(this, "$packageName.files", f)
                runOnUiThread {
                    startActivity(Intent(Intent.ACTION_VIEW).apply {
                        setDataAndType(uri, "application/vnd.android.package-archive")
                        addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
                    })
                }
            } catch (e: Exception) {
                toWeb(JSONObject().put("apkState", "error").put("error", e.message ?: e.toString()))
            }
        }.start()
    }

    // ---------- 화면(mobile.html)이 부르는 것 ----------
    inner class Bridge {
        @JavascriptInterface fun getItem(k: String): String? = store.getString(k, null)
        @JavascriptInterface fun setItem(k: String, v: String?) {
            if (v == null) store.edit().remove(k).apply() else store.edit().putString(k, v).apply()
        }

        /** 짝짓기가 끝나면 PC의 다른 주소들도 기억(같은 Wi-Fi·Tailscale) */
        @JavascriptInterface fun pcPaired(json: String) {
            try {
                val o = JSONObject(json)
                val port = o.optInt("port", 8766)
                val ips = o.optJSONArray("addresses") ?: JSONArray()
                val more = (0 until ips.length()).map { "${ips.getString(it)}:$port" }
                saveAddresses(listOf(current) + addresses() + more)
            } catch (e: Exception) { }
        }

        @JavascriptInterface fun appInfo(): String = JSONObject()
            .put("version", BuildConfig.VERSION_NAME).put("versionCode", BuildConfig.VERSION_CODE)
            .put("uiSha", updates.uiSha().take(7)).put("uiSource", updates.uiSource())
            .put("tokenSet", updates.token.isNotEmpty()).put("lastCheck", updates.lastCheck())
            .put("pc", current).put("addresses", JSONArray(addresses())).toString()

        @JavascriptInterface fun setGithubToken(t: String) { updates.token = t }
        @JavascriptInterface fun checkUpdate() = checkUpdates(true)
        @JavascriptInterface fun applyUi() = runOnUiThread { if (current.isNotEmpty()) web.loadUrl("http://$current/m") }
        @JavascriptInterface fun resetUi() { updates.resetUi(); applyUi() }
        @JavascriptInterface fun installApk() = runOnUiThread { this@MainActivity.installApk() }
        @JavascriptInterface fun reconnect() = runOnUiThread { probe(false) }
        @JavascriptInterface fun retry() = runOnUiThread {
            showLocal(page("PC의 Hearth를 찾는 중…", "<div class='sp'></div>"))
            probe(true)
        }
        @JavascriptInterface fun connect(addr: String) = runOnUiThread { connectTo(addr) }
        @JavascriptInterface fun scanQr() = runOnUiThread {
            IntentIntegrator(this@MainActivity)
                .setDesiredBarcodeFormats(IntentIntegrator.QR_CODE)
                .setPrompt("PC Hearth 설정의 연결 QR을 비추세요")
                .setBeepEnabled(false)
                .setOrientationLocked(false)
                .initiateScan()
        }
        @JavascriptInterface fun changePc() = runOnUiThread {
            listOf("hearth_m_token", "hearth_m_device", "hearth_m_chat").forEach { store.edit().remove(it).apply() }
            pcPrefs.edit().remove("addresses").apply()
            showConnect("")
        }
        @JavascriptInterface fun openExternal(url: String) = runOnUiThread {
            startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url)))
        }
    }

    @Deprecated("Activity 결과는 이 앱에서 이 방식으로 충분하다")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        val scan = IntentIntegrator.parseActivityResult(requestCode, resultCode, data)
        if (scan != null && requestCode == IntentIntegrator.REQUEST_CODE) {
            if (scan.contents != null) connectTo(scan.contents)
            return
        }
        if (requestCode != PICK) return super.onActivityResult(requestCode, resultCode, data)
        val uris: Array<Uri>? = when {
            resultCode != RESULT_OK || data == null -> null
            data.clipData != null -> Array(data.clipData!!.itemCount) { data.clipData!!.getItemAt(it).uri }
            data.data != null -> arrayOf(data.data!!)
            else -> null
        }
        fileCallback?.onReceiveValue(uris)
        fileCallback = null
    }

    /** 뒤로 가기: 화면(hearthBack)이 문서 보기를 닫거나 묻기 탭으로. 더 갈 곳이 없으면 앱을 뒤로 보낸다 */
    @Deprecated("뒤로 가기: 화면에 먼저 묻는다")
    override fun onBackPressed() {
        web.evaluateJavascript("(window.hearthBack && window.hearthBack()) ? 1 : 0") { r ->
            if (r?.trim('"') != "1") moveTaskToBack(true)
        }
    }

    companion object {
        const val PICK = 7
        const val BG = 0xFF1E1E1E.toInt()
    }
}
