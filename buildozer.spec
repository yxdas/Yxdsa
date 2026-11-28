[app]
title = Mafia City
package.name = mafiacity
package.domain = org.mafiacity
source.dir = .
source.include_exts = py,png,jpg,kv,atlas,ttf
source.include_patterns = fonts/*
version = 1.0
requirements = python3,kivy==2.3.0,arabic-reshaper,future
orientation = portrait
fullscreen = 0
android.permissions = INTERNET,ACCESS_NETWORK_STATE,ACCESS_WIFI_STATE
android.api = 33
android.minapi = 21
android.archs = arm64-v8a, armeabi-v7a
android.accept_sdk_license = True

[buildozer]
log_level = 2
warn_on_root = 1
