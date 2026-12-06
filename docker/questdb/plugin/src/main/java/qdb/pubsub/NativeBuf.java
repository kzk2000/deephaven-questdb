package qdb.pubsub;

import io.questdb.std.Unsafe;

import java.nio.Buffer;
import java.nio.ByteBuffer;

/** A direct ByteBuffer plus its native address, so QuestDB's codec can write into it in place. */
final class NativeBuf {
    private static final long ADDRESS_OFFSET;

    static {
        try {
            ADDRESS_OFFSET = Unsafe.getUnsafe().objectFieldOffset(Buffer.class.getDeclaredField("address"));
        } catch (NoSuchFieldException e) {
            throw new ExceptionInInitializerError(e);
        }
    }

    final ByteBuffer bb;
    final long addr;
    final int cap;

    NativeBuf(int capacity) {
        bb = ByteBuffer.allocateDirect(capacity);
        addr = Unsafe.getUnsafe().getLong(bb, ADDRESS_OFFSET);
        cap = capacity;
    }
}
