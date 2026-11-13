// Hearth 안드로이드 앱: PC의 Hearth(휴대폰 연결)에 붙는 WebView 껍데기.
// 화면(ui/mobile.html)은 APK 안에 넣고, 앱이 GitHub에서 새 화면·새 APK를 받아 바꾼다(UpdateManager.kt).
// 색인·대화·AI는 모두 PC에 있다 — 앱에는 파이썬이 없다(Five Ways와 다른 점).
import java.util.Properties

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

// 서명 열쇠: 저장소에는 넣지 않는다. ~/.hearth/keystore.properties + hearth.keystore (Windows: %USERPROFILE%\.hearth).
// 새 버전 APK로 덮어 깔려면 늘 같은 열쇠로 서명해야 한다 — 이 폴더는 따로 보관(잃으면 앱을 지웠다 다시 깔고 다시 연결).
val keyDir = File(System.getProperty("user.home"), ".hearth")
val keyProps = Properties().apply {
    val f = File(keyDir, "keystore.properties")
    if (f.exists()) f.inputStream().use { load(it) }
}

android {
    namespace = "com.hearth.app"
    compileSdk = 35

    defaultConfig {
        applicationId = "com.hearth.app"
        minSdk = 26
        targetSdk = 35
        versionCode = 1           // 새 APK를 GitHub 릴리스(android-vX.Y)에 올릴 때마다 1씩 올리고 versionName도 같이
        versionName = "1.0"
    }

    signingConfigs {
        create("release") {
            if (keyProps.isNotEmpty()) {
                storeFile = File(keyProps["storeFile"] as String).let { if (it.isAbsolute) it else File(keyDir, it.path) }
                storePassword = keyProps["storePassword"] as String
                keyAlias = keyProps["keyAlias"] as String
                keyPassword = keyProps["keyPassword"] as String
            }
        }
    }
    buildTypes {
        release {
            isMinifyEnabled = false
            signingConfig = if (keyProps.isNotEmpty()) signingConfigs.getByName("release") else signingConfigs.getByName("debug")
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions { jvmTarget = "17" }
    buildFeatures { buildConfig = true }
    sourceSets["main"].assets.srcDir(layout.buildDirectory.dir("hearthassets"))
}

dependencies {
    implementation("androidx.core:core:1.13.1")                      // FileProvider(받은 APK 설치)
    implementation("com.journeyapps:zxing-android-embedded:4.3.0")   // 앱 안에서 PC 화면의 QR 찍기
}

// 저장소의 휴대폰 화면(ui/mobile.html)과 아이콘을 APK에 넣고, 지금 커밋을 적어 둔다(업데이트 비교용)
val repoDir: File = rootDir.parentFile
val copyHearthUi by tasks.registering(Sync::class) {
    from(File(repoDir, "ui")) { include("mobile.html", "hearth.svg", "hearth.png") }
    into(layout.buildDirectory.dir("hearthassets/ui"))
    outputs.upToDateWhen { false }
    doLast {
        val p = ProcessBuilder("git", "-C", repoDir.absolutePath, "rev-parse", "HEAD").start()
        File(destinationDir, "BUILD_COMMIT").writeText(p.inputStream.bufferedReader().readText().trim())
    }
}
tasks.named("preBuild") { dependsOn(copyHearthUi) }
