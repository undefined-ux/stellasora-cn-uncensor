package io.github.undefinedux.stellasoracncensorremover.ui

import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.StrokeJoin
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.graphics.vector.path
import androidx.compose.ui.unit.dp

object AppIcons {
    val Server: ImageVector by lazy {
        ImageVector.Builder(
            name = "Server",
            defaultWidth = 24.dp,
            defaultHeight = 24.dp,
            viewportWidth = 24f,
            viewportHeight = 24f,
        ).apply {
            path(
                stroke = SolidColor(Color.Black),
                strokeLineWidth = 1.8f,
                strokeLineCap = StrokeCap.Round,
                strokeLineJoin = StrokeJoin.Round,
            ) {
                // Top server box
                moveTo(4f, 5.5f)
                curveTo(4f, 4.67f, 4.67f, 4f, 5.5f, 4f)
                horizontalLineTo(18.5f)
                curveTo(19.33f, 4f, 20f, 4.67f, 20f, 5.5f)
                verticalLineTo(9.5f)
                curveTo(20f, 10.33f, 19.33f, 11f, 18.5f, 11f)
                horizontalLineTo(5.5f)
                curveTo(4.67f, 11f, 4f, 10.33f, 4f, 9.5f)
                close()
                // Bottom server box
                moveTo(4f, 14.5f)
                curveTo(4f, 13.67f, 4.67f, 13f, 5.5f, 13f)
                horizontalLineTo(18.5f)
                curveTo(19.33f, 13f, 20f, 13.67f, 20f, 14.5f)
                verticalLineTo(18.5f)
                curveTo(20f, 19.33f, 19.33f, 20f, 18.5f, 20f)
                horizontalLineTo(5.5f)
                curveTo(4.67f, 20f, 4f, 19.33f, 4f, 18.5f)
                close()
                // Status dots / lines
                moveTo(8f, 7.5f)
                horizontalLineTo(8.01f)
                moveTo(8f, 16.5f)
                horizontalLineTo(8.01f)
                moveTo(12f, 7.5f)
                horizontalLineTo(16f)
                moveTo(12f, 16.5f)
                horizontalLineTo(16f)
            }
        }.build()
    }

    val Terminal: ImageVector by lazy {
        ImageVector.Builder(
            name = "Terminal",
            defaultWidth = 24.dp,
            defaultHeight = 24.dp,
            viewportWidth = 24f,
            viewportHeight = 24f,
        ).apply {
            path(
                stroke = SolidColor(Color.Black),
                strokeLineWidth = 1.8f,
                strokeLineCap = StrokeCap.Round,
                strokeLineJoin = StrokeJoin.Round,
            ) {
                moveTo(4.5f, 5f)
                horizontalLineTo(19.5f)
                curveTo(20.33f, 5f, 21f, 5.67f, 21f, 6.5f)
                verticalLineTo(17.5f)
                curveTo(21f, 18.33f, 20.33f, 19f, 19.5f, 19f)
                horizontalLineTo(4.5f)
                curveTo(3.67f, 19f, 3f, 18.33f, 3f, 17.5f)
                verticalLineTo(6.5f)
                curveTo(3f, 5.67f, 3.67f, 5f, 4.5f, 5f)
                close()
                moveTo(7.5f, 9.5f)
                lineTo(10.5f, 12f)
                lineTo(7.5f, 14.5f)
                moveTo(12.5f, 14.5f)
                horizontalLineTo(16.5f)
            }
        }.build()
    }

    val Copy: ImageVector by lazy {
        ImageVector.Builder(
            name = "Copy",
            defaultWidth = 24.dp,
            defaultHeight = 24.dp,
            viewportWidth = 24f,
            viewportHeight = 24f,
        ).apply {
            path(
                stroke = SolidColor(Color.Black),
                strokeLineWidth = 1.8f,
                strokeLineCap = StrokeCap.Round,
                strokeLineJoin = StrokeJoin.Round,
            ) {
                moveTo(9f, 9f)
                horizontalLineTo(18f)
                curveTo(19.1f, 9f, 20f, 9.9f, 20f, 11f)
                verticalLineTo(19f)
                curveTo(20f, 20.1f, 19.1f, 21f, 18f, 21f)
                horizontalLineTo(9f)
                curveTo(7.9f, 21f, 7f, 20.1f, 7f, 19f)
                verticalLineTo(11f)
                curveTo(7f, 9.9f, 7.9f, 9f, 9f, 9f)
                close()
                moveTo(5f, 15f)
                horizontalLineTo(4.5f)
                curveTo(3.67f, 15f, 3f, 14.33f, 3f, 13.5f)
                verticalLineTo(5.5f)
                curveTo(3f, 4.67f, 3.67f, 4f, 4.5f, 4f)
                horizontalLineTo(13.5f)
                curveTo(14.33f, 4f, 15f, 4.67f, 15f, 5.5f)
                verticalLineTo(6f)
            }
        }.build()
    }

    val Trash: ImageVector by lazy {
        ImageVector.Builder(
            name = "Trash",
            defaultWidth = 24.dp,
            defaultHeight = 24.dp,
            viewportWidth = 24f,
            viewportHeight = 24f,
        ).apply {
            path(
                stroke = SolidColor(Color.Black),
                strokeLineWidth = 1.8f,
                strokeLineCap = StrokeCap.Round,
                strokeLineJoin = StrokeJoin.Round,
            ) {
                moveTo(4f, 7f)
                horizontalLineTo(20f)
                moveTo(9f, 4f)
                horizontalLineTo(15f)
                moveTo(6f, 7f)
                lineTo(7f, 19f)
                curveTo(7.08f, 19.85f, 7.8f, 20.5f, 8.65f, 20.5f)
                horizontalLineTo(15.35f)
                curveTo(16.2f, 20.5f, 16.92f, 19.85f, 17f, 19f)
                lineTo(18f, 7f)
                moveTo(10f, 11f)
                verticalLineTo(16.5f)
                moveTo(14f, 11f)
                verticalLineTo(16.5f)
            }
        }.build()
    }
}
