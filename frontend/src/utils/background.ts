/**
 * 背景卡片预览样式（设置页 / 沉浸态背景面板共用，避免两处各写一套）
 *
 * 三级回退：manifest.thumbnail → manifest.preview（CSS 渐变） → 兜底纯黑。
 * 注意 video 不用 thumbnail 走 background-image：缩略图可能只是某一帧，
 * 设置页会额外用 <video> 取首帧，所以这里对 video 跳过 thumbnail。
 */
import { api } from '@/api'

export function bgThumbStyle(bg: any): Record<string, string> {
  if (bg?.thumbnail && bg.type !== 'video') {
    return {
      backgroundImage: `url(${api.backgrounds.rawUrl(bg.id, bg.thumbnail)})`,
      backgroundSize: 'cover',
      backgroundPosition: 'center',
    }
  }
  if (bg?.preview) return { background: bg.preview }
  return { background: 'linear-gradient(135deg, #080808, #000000)' }
}

/**
 * 沉浸态背景面板用的卡片样式：在 bgThumbStyle 基础上再补一层
 * 「图片 / 轮播首图」的真实画面 —— 这两类背景通常不写 thumbnail，
 * 只靠 preview 渐变会显得全是色块，分不出是哪张照片。
 */
export function bgCardStyle(bg: any): Record<string, string> {
  const base = bgThumbStyle(bg)
  if (!bg?.thumbnail && (bg.type === 'image' || bg.type === 'slideshow')) {
    const file = bg.type === 'slideshow'
      ? (Array.isArray(bg.images) && bg.images[0]) || ''
      : (bg.entry || '')
    if (file) {
      return {
        backgroundImage: `url(${api.backgrounds.rawUrl(bg.id, file)})`,
        backgroundSize: 'cover',
        backgroundPosition: 'center',
      }
    }
  }
  return base
}

/**
 * 「默认渐变」卡片（无背景）：按当前主题给出真实底光。
 * 科技白/护眼主题是浅色底，若沿用深色渐变会显示成一块黑，与界面割裂。
 */
export function defaultBgStyleFor(theme: string): Record<string, string> {
  if (theme === 'tech-white') {
    return {
      background:
        'radial-gradient(58% 54% at 6% 0%, rgba(37,99,235,.15), transparent 62%),' +
        'radial-gradient(44% 44% at 94% 2%, rgba(124,58,237,.11), transparent 60%),' +
        'radial-gradient(52% 48% at 62% 102%, rgba(14,165,233,.12), transparent 64%),' +
        'linear-gradient(158deg, #ffffff 0%, #f6faff 46%, #ecf2fe 100%)',
    }
  }
  if (theme === 'eye-care') {
    return { background: 'radial-gradient(ellipse at 30% 20%, #faf3df 0%, #f4ecd6 70%)' }
  }
  return { background: 'radial-gradient(ellipse at 30% 20%, #080808 0%, #000000 70%)' }
}
