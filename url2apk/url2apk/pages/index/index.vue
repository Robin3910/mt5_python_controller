<template>
 <web-view src="http://159.75.33.185/"></web-view>
</template>

<script>
	export default {
		data() {
			return {
				title: 'Main'
			}
		},
		onLoad() {

		},
		onReady() {
			// pages.json 里 navigationStyle 为 custom，页面是沉浸式全屏的，
			// web-view 默认从屏幕最顶端开始，会盖住手机状态栏（电量/时间那一行）。
			// 这里把内嵌 webview 往下挪一个状态栏高度，并相应缩短高度。
			// #ifdef APP-PLUS
			const sysInfo = uni.getSystemInfoSync()
			const statusBarHeight = sysInfo.statusBarHeight || 0
			const windowHeight = sysInfo.windowHeight || sysInfo.screenHeight || 0
			const currentWebview = this.$scope.$getAppWebview()
			// web-view 子窗口在页面渲染完成后才创建，延迟取，取不到再重试一次。
			const applyStyle = (retry) => {
				setTimeout(() => {
					const wv = currentWebview.children()[0]
					if (!wv) {
						if (retry > 0) applyStyle(retry - 1)
						return
					}
					wv.setStyle({
						top: statusBarHeight,
						height: windowHeight - statusBarHeight,
						scalable: false
					})
				}, 200)
			}
			applyStyle(3)
			// #endif
		},
		methods: {

		}
	}
</script>

<style>

</style>
