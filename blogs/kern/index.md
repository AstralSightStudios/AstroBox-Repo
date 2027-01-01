---
type: "资源推荐"
title: "赋予快应用原生之力"
subtitle: "让手环在快应用内流畅运行原生 2D/3D 游戏、计算物理效果、渲染复杂动效"
author: "OrPudding & 蜃晞芒"
date: 2026-12-29
cover: "https://raw.githubusercontent.com/AstralSightStudios/AstroBox-Repo/refs/heads/main/blogs/kern/banner.webp"
---

![引擎成果展示](https://raw.githubusercontent.com/AstralSightStudios/AstroBox-Repo/refs/heads/main/blogs/kern/mix.webp)

**题记**

Kern 是我们献给 VelaOS 社区的一份礼物。

我们希望把原本只能停留在实验、逆向和原生开发者手里的能力，变成任何快应用都可以调用的游戏运行时。它不只是一个引擎，也是一组已经可以运行、可以游玩、可以继续扩展的作品。

Kern 运行在小米手环上，以 Canopus 模块的形式常驻系统，向接入它的快应用提供图形、3D、触摸、传感器和蓝牙音频能力。引擎只需安装一次，所有接入 Kern 的快应用都可以调用这些原生能力。

**实现原理**

游戏逻辑用 Rust 或 C 编写，经 WebAssembly 预编译为 Cortex-M33 机器码，随 RPK 分发。快应用负责安装、启动和页面，画面交给 Kern 渲染。同一个 RPK 可以在四款手环上运行，屏幕和固件差异由引擎处理。

**2D 渲染**

我们首次实现了手环上的 GPU 加速 2D 渲染，让 CPU 与 GPU 协同工作，在屏幕上呈现多层像素精灵、实时光影与半透明混合效果。

Kern 会先检查绘制命令，找出画面中需要更新的区域。GPU 处理大面积的缩放、旋转、遮罩和混合，零碎小图由 CPU 绘制。

在《深海突围》里，轻轻倾斜手腕，就能驾驶潜艇从两群水母之间穿过去。Kern 把潜艇、水母和礁石这些像素精灵分层绘制，并叠加半透明的蓝光，照亮潜艇前方的海水。

![深海突围](https://raw.githubusercontent.com/AstralSightStudios/AstroBox-Repo/refs/heads/main/blogs/kern/dive.webp)

**3D 渲染**

我们首次实现了在 Cortex-M33 手环上运行具备网格、实时光照、RGB565 纹理映射、动态雾效和逐像素深度测试的完整 3D 渲染管线。

《潮灯》里，你是一名点灯人，要驾船走遍八座岛屿，重新点亮群岛的灯塔。驶向岸边时，先是灯塔的轮廓浮出海雾，接着才看清岸上的屋顶和栈桥。Kern 根据距离计算雾的浓淡，再逐像素判断前后遮挡。船绕过礁石时，被挡住的海岸便一点点显露出来。

岛上的光线随昼夜变化，涨落的潮水还会改变通往灯塔的路。去砂脊要等退潮露出沙埂，到了钟石，却得等涨潮才能把船开进去。

![潮灯](https://raw.githubusercontent.com/AstralSightStudios/AstroBox-Repo/refs/heads/main/blogs/kern/tide.webp)

《云际航线》把送信的路搬到了空中。往返五座机场的途中，还能接下空投物资和雪山救援的任务。游戏把手环加速度计测到的倾斜幅度转成操纵杆的输入。穿桥时，3D 镜头紧跟机身，桥面从头顶掠过。降落前收小油门，沿着引导箭头下降，接地前再轻轻拉平机身。

![云际航线中的穿桥挑战](https://raw.githubusercontent.com/AstralSightStudios/AstroBox-Repo/refs/heads/main/blogs/kern/skybound.webp)

**物理模拟**

我们首次实现了手环上刚体与流体的实时交互模拟。Kern 将流体离散为大量粒子，利用空间网格快速查找相邻粒子，计算粒子间的压力、黏性和表面张力。当粒子与刚体发生碰撞时，引擎会同时修正粒子的运动轨迹，并根据碰撞位置和冲量更新刚体的线速度与角速度。

打开《Kern 测试》的「物理场景」，把手腕往左一倾，游戏会根据加速度计的读数调整重力方向，水和木箱一起滑向左边。试着把橡胶球和石球从同一高度松开，两种材质的弹性不同，橡胶球会弹得更高。

还可以用一根手指拨动中央的十字木轮，同时用另一根手指搅动水面。Kern 会逐步计算水滴与叶片的碰撞。松手后，还能看见水流绕过木轮，在盒子里来回游荡。

![Kern 测试的物理场景](https://raw.githubusercontent.com/AstralSightStudios/AstroBox-Repo/refs/heads/main/blogs/kern/physics.webp)

**音频输出**

我们首次实现了手环端从实时混音、SBC 编码到蓝牙音频输出的完整音频链路，配合动态延迟补偿与自动谱面生成，让手环也能游玩真正意义上的音游。

《星键》里，彩色星块沿四条轨道落下，中心碰到白线时轻点琴键，遇到长条就按住直到尾端。Kern 在手环上完成混音和 SBC 编码，再通过 A2DP 把声音直接送到蓝牙耳机，提供延迟校准与动态延迟补偿。

想弹自己熟悉的歌，打开手机上的「星键同步器」导入本地音乐，选好难度，就能把自动生成的谱面和歌曲一起同步到手环。

![星键](https://raw.githubusercontent.com/AstralSightStudios/AstroBox-Repo/refs/heads/main/blogs/kern/star-keys.webp)

**Kern 官方作品**

除了底层的引擎能力，我们还将《Kern 测试》《星键》和《潮灯》免费开放给所有用户和开发者体验。这些作品既是 Kern 的示范，也是我们交给社区的第一批内容。

*Kern 测试*：跑分、2D、3D、物理和传感器。免费

*星键*：四轨音游，可连接蓝牙耳机，导入本地歌曲，自动生成谱面。免费

*潮灯*：3D 群岛冒险，把熄灭的灯一盏盏点亮。免费

*深海突围*：倾斜手腕操控潜艇，搜集星光升级潜艇，闯过四片海域，挑战四个首领。3 元

*云际航线*：驾驶三款飞机，完成 28 趟主线任务和 12 趟居民支线。5 元

**购买须知**

所有作品都需要先安装 Kern。《深海突围》和《云际航线》需另行购买。

**支持设备**

- 小米手环 9 Pro 固件版本：3.1.190
- 小米手环 10 / NFC 固件版本：3.1.33
- 小米手环 10 Pro 固件版本：3.101.043
- 小米手环 11 / NFC 固件版本：4.100.179 / 14.100.211

**尾声**

Kern 是我们献给 VelaOS 社区的礼物。

希望你拿起手环时，看到的不只是硬件限制，也能看到一个可以被创造、被游玩、被继续扩大的小小世界。
