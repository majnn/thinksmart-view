# 画报主题的天气照片 · 出处和许可

2026-12-18 Claude r89：「画报」主题的天气画报用的 18 张风景照（`gallery.js` 里的 `WX_PHOTO` / `WX_PICK`）。
都来自 [Wikimedia Commons](https://commons.wikimedia.org/) 的「精选图片」（Featured pictures），许可是 CC BY 或 CC BY-SA：
可以修改、再发布，但要写明作者和许可，并说明改了什么。

- **改了什么**：原图缩小到正好能铺满 1920×1280（横屏 1280×800、竖屏 800×1280 都不用放大），转成 sRGB 的 WebP（质量 72–80），
  去掉了 EXIF 和色彩配置文件。大屏上按 `object-fit: cover` 裁切显示（竖屏取中间一段，`WX_PHOTO` 的 `p` 是取景位置）；
  没有单独照片的时段借同一种天气的另一张，上面盖一层半透明的夜色或暗色，雨雪天还叠着代码画的雨丝、雪花。
- **许可**：CC BY-SA 的照片，改过的这些文件同样按原来的 CC BY-SA 许可发布；CC BY 的照片按原来的 CC BY 许可发布。
  它们不受仓库代码许可的约束。
- **署名**：大屏左上角写着地方、作者和许可（「摄影 作者 · 许可」）；完整出处就是下面这张表。

| 文件 | 用在（天气·时段） | 地方 | 原图（Commons 页面） | 作者 | 许可 | 尺寸 |
|---|---|---|---|---|---|---|
| `clear-dawn.webp` | 晴·清晨、少云·清晨 | 新西兰 · 西尔维斯特湖 | [Lake Sylvester during the sunrise, Kahurangi, New Zealand.jpg](https://commons.wikimedia.org/wiki/File:Lake_Sylvester_during_the_sunrise,_Kahurangi,_New_Zealand.jpg) | Michal Klajban | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) | 2763×1280 |
| `clear-day.webp` | 晴·白天 | 瑞士 · 圣莫里茨湖 | [Sankt Moritz Lake Piz Muragl.jpg](https://commons.wikimedia.org/wiki/File:Sankt_Moritz_Lake_Piz_Muragl.jpg) | Isiwal | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) | 1920×1280 |
| `clear-dusk.webp` | 晴·傍晚 | 冰岛 · 杰古沙龙冰河湖 | [Jokulsarlon lake, Iceland.jpg](https://commons.wikimedia.org/wiki/File:Jokulsarlon_lake,_Iceland.jpg) | Kenny Muir | [CC BY 2.0](https://creativecommons.org/licenses/by/2.0/) | 1936×1280 |
| `clear-night.webp` | 晴·夜晚、少云·夜晚 | 威尔士 · 奥格温河谷的银河 | [Llyn Ogwen Milky Way.jpg](https://commons.wikimedia.org/wiki/File:Llyn_Ogwen_Milky_Way.jpg) | John Badham | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) | 2334×1280 |
| `partly-day.webp` | 少云·白天 | 喜马拉雅 · 克里尚萨尔湖 | [Krishansar Lake, Sonmarg, Kashmir valley, India 01.jpg](https://commons.wikimedia.org/wiki/File:Krishansar_Lake,_Sonmarg,_Kashmir_valley,_India_01.jpg) | Rohit Sharma | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) | 1920×1280 |
| `partly-dusk.webp` | 少云·傍晚 | 尼泊尔 · 朗塘的日落 | [Sunset in the Himalayas.jpg](https://commons.wikimedia.org/wiki/File:Sunset_in_the_Himalayas.jpg) | Sergey Pesterev | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) | 1920×1282 |
| `cloudy-day.webp` | 阴·白天、阴·夜晚（盖一层夜色） | 波兰 · 雨后的贝斯基德山 | [Żywiec Beskids after rain 04.jpg](https://commons.wikimedia.org/wiki/File:%C5%BBywiec_Beskids_after_rain_04.jpg) | Pudelek | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) | 1920×1280 |
| `cloudy-dusk.webp` | 阴·清晨、阴·傍晚 | 加拿大 · 暴风雨前的艾萨克湖 | [Isaac Lake during golden hour, moments before a storm (DSCF2631).jpg](https://commons.wikimedia.org/wiki/File:Isaac_Lake_during_golden_hour,_moments_before_a_storm_(DSCF2631).jpg) | Trougnouf | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) | 1920×1281 |
| `rain-day.webp` | 雨·清晨（盖一层暗色）、雨·白天、雨·傍晚（盖一层暗色）、雨·夜晚（盖一层夜色） | 苏格兰 · 雨中的拉斯丘陵 | [Rain over Beinn Eich, Luss Hills, Scotland.jpg](https://commons.wikimedia.org/wiki/File:Rain_over_Beinn_Eich,_Luss_Hills,_Scotland.jpg) | Michal Klajban | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) | 2312×1280 |
| `storm-day.webp` | 雷雨·清晨（盖一层暗色）、雷雨·白天 | 老挝 · 万荣的雨季 | [Sunlight and stormy sky over the mountains and paddy fields in Vang Vieng, Laos.jpg](https://commons.wikimedia.org/wiki/File:Sunlight_and_stormy_sky_over_the_mountains_and_paddy_fields_in_Vang_Vieng,_Laos.jpg) | Basile Morin | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) | 1920×1280 |
| `storm-night.webp` | 雷雨·傍晚、雷雨·夜晚 | 突尼斯 · 加利特岛的闪电 | [Coup de foudre et bateaux amarrées aux cotes de la Galite.jpg](https://commons.wikimedia.org/wiki/File:Coup_de_foudre_et_bateaux_amarr%C3%A9es_aux_cotes_de_la_Galite.jpg) | Atef Ouni | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) | 1920×1282 |
| `snow-dawn.webp` | 雪·清晨 | 意大利 · 马尔莫拉达峰 | [Marmolada Sunset.jpg](https://commons.wikimedia.org/wiki/File:Marmolada_Sunset.jpg) | Dmitry A. Mottl | [CC BY-SA 3.0](https://creativecommons.org/licenses/by-sa/3.0/) | 1920×1280 |
| `snow-day.webp` | 雪·白天 | 俄罗斯 · 冬天的塔加奈山 | [Зимний Таганай.jpg](https://commons.wikimedia.org/wiki/File:%D0%97%D0%B8%D0%BC%D0%BD%D0%B8%D0%B9_%D0%A2%D0%B0%D0%B3%D0%B0%D0%BD%D0%B0%D0%B9.jpg) | Евгений774 | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) | 1920×1280 |
| `snow-dusk.webp` | 雪·傍晚 | 德国 · 雪中的特鲁帕赫河谷 | [Truppachtal Erlen Schnee-20190204-RM-173136.jpg](https://commons.wikimedia.org/wiki/File:Truppachtal_Erlen_Schnee-20190204-RM-173136.jpg) | Ermell | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) | 1920×1494 |
| `snow-night.webp` | 雪·夜晚 | 瑞士 · 楚格老城的雪夜 | [CH.ZG.Zug View from Guggi 01 16x9+R 8192x4608 Br058 gp denoising Br075.jpg](https://commons.wikimedia.org/wiki/File:CH.ZG.Zug_View_from_Guggi_01_16x9%2BR_8192x4608_Br058_gp_denoising_Br075.jpg) | Roy Egloff | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) | 2276×1280 |
| `fog-dawn.webp` | 雾·清晨 | 爱沙尼亚 · 卡凯尔达亚沼泽 | [Hommikune udu Kakerdaja rabas.jpg](https://commons.wikimedia.org/wiki/File:Hommikune_udu_Kakerdaja_rabas.jpg) | Abrget47j | [CC BY-SA 3.0](https://creativecommons.org/licenses/by-sa/3.0/) | 1920×1282 |
| `fog-day.webp` | 雾·白天、雾·夜晚（盖一层夜色） | 乌克兰 · 锡涅维尔国家公园 | [21-224-5054 NNP Synevyr RB 18.jpg](https://commons.wikimedia.org/wiki/File:21-224-5054_NNP_Synevyr_RB_18.jpg) | Rbrechko | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) | 1920×1280 |
| `fog-dusk.webp` | 雾·傍晚 | 法国 · 孚日山区的云海 | [Vallee-brouillard.jpg](https://commons.wikimedia.org/wiki/File:Vallee-brouillard.jpg) | Thomas Bresson | [CC BY 3.0](https://creativecommons.org/licenses/by/3.0/) | 1960×1280 |
