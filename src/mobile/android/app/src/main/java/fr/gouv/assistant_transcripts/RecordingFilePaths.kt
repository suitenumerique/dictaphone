package fr.gouv.assistant_transcripts

import android.content.Context
import java.io.File

internal class RecordingFilePaths(private val filesDir: File, packageName: String) {
    constructor(context: Context) : this(context.filesDir, context.packageName)

    private val currentPrefix = "${filesDir.absolutePath}/"
    private val legacyPrefix = Regex(
        "^/(?:data/data|(?:data|mnt/expand/[^/]+)/(?:user|user_de)/[0-9]+)/" +
            "${Regex.escape(packageName)}/files/"
    )

    /**
     * Keeps the path below filesDir, including for files saved before Android moved
     * the app between internal and adopted storage. Other absolute paths are preserved.
     */
    fun forStorage(path: String): String {
        val filePath = path.removePrefix("file://")
        return if (filePath.startsWith(currentPrefix)) {
            filePath.removePrefix(currentPrefix)
        } else {
            filePath.replaceFirst(legacyPrefix, "")
        }
    }

    /** Resolves a stored path against this process's filesDir without touching the file. */
    fun resolve(path: String): File? {
        val storedPath = forStorage(path)
        val file = File(storedPath)
        if (file.isAbsolute) return file
        if (storedPath.isEmpty() || storedPath.split('/').any { it == "." || it == ".." }) {
            return null
        }
        return File(filesDir, storedPath)
    }
}
