package qdb.deephaven.tds;

import io.deephaven.chunk.WritableChunk;
import io.deephaven.chunk.attributes.Any;
import io.deephaven.chunk.attributes.Values;
import io.deephaven.engine.rowset.RowSetFactory;
import io.deephaven.engine.table.BasicDataIndex;
import io.deephaven.engine.table.ColumnDefinition;
import io.deephaven.engine.table.impl.TableUpdateMode;
import io.deephaven.engine.table.impl.locations.ColumnLocation;
import io.deephaven.engine.table.impl.locations.TableKey;
import io.deephaven.engine.table.impl.locations.TableLocation;
import io.deephaven.engine.table.impl.locations.TableLocationKey;
import io.deephaven.engine.table.impl.locations.impl.AbstractColumnLocation;
import io.deephaven.engine.table.impl.locations.impl.AbstractTableLocation;
import io.deephaven.engine.table.impl.locations.impl.AbstractTableLocationProvider;
import io.deephaven.engine.table.impl.locations.impl.StandaloneTableKey;
import io.deephaven.engine.table.impl.locations.impl.StandaloneTableLocationKey;
import io.deephaven.engine.table.impl.sources.regioned.ColumnRegionByte;
import io.deephaven.engine.table.impl.sources.regioned.ColumnRegionChar;
import io.deephaven.engine.table.impl.sources.regioned.ColumnRegionDouble;
import io.deephaven.engine.table.impl.sources.regioned.ColumnRegionFloat;
import io.deephaven.engine.table.impl.sources.regioned.ColumnRegionInt;
import io.deephaven.engine.table.impl.sources.regioned.ColumnRegionLong;
import io.deephaven.engine.table.impl.sources.regioned.ColumnRegionObject;
import io.deephaven.engine.table.impl.sources.regioned.ColumnRegionShort;
import io.deephaven.generic.region.AppendOnlyFixedSizePageRegionByte;
import io.deephaven.generic.region.AppendOnlyFixedSizePageRegionChar;
import io.deephaven.generic.region.AppendOnlyFixedSizePageRegionDouble;
import io.deephaven.generic.region.AppendOnlyFixedSizePageRegionFloat;
import io.deephaven.generic.region.AppendOnlyFixedSizePageRegionInt;
import io.deephaven.generic.region.AppendOnlyFixedSizePageRegionLong;
import io.deephaven.generic.region.AppendOnlyFixedSizePageRegionObject;
import io.deephaven.generic.region.AppendOnlyFixedSizePageRegionShort;
import io.deephaven.generic.region.AppendOnlyRegionAccessor;

import java.util.List;

/** The single-location TableLocationProvider / TableLocation / ColumnLocation of a TDS table (mirrors PythonTableDataService). */
final class TdsLocations {
    private TdsLocations() {
    }

    private static final long MASK = 0x7FFFFFFFFFFL; // 2^43 - 1, as PythonTableDataService
    private static final Object TOKEN = new Object();

    /** what the locations need from the table */
    interface Source {
        long size();

        Layout layout();

        /** rows [first, first + dst.size) of column {@code col} into {@code dst} */
        void read(long first, int col, WritableChunk<Values> dst) throws Exception;

        int pageSize();
    }

    static final class Provider extends AbstractTableLocationProvider {
        final Location location;
        private final TableLocationKey key = StandaloneTableLocationKey.getInstance();

        Provider(Source src) {
            super(StandaloneTableKey.getInstance(), true, TableUpdateMode.APPEND_ONLY, TableUpdateMode.APPEND_ONLY);
            this.location = new Location(getKey(), key, src);
        }

        @Override
        protected TableLocation makeTableLocation(TableLocationKey locationKey) {
            return location;
        }

        @Override
        public void refresh() {
            handleTableLocationKeyAdded(key);
        }

        @Override
        protected void activateUnderlyingDataSource() {
            handleTableLocationKeyAdded(key);
            activationSuccessful(TOKEN);
        }

        @Override
        protected void deactivateUnderlyingDataSource() {
        }

        @Override
        protected <T> boolean matchSubscriptionToken(T token) {
            return token == TOKEN;
        }

        @Override
        public String getImplementationName() {
            return "QuestDbTdsProvider";
        }
    }

    static final class Location extends AbstractTableLocation {
        private final Source src;
        private long published = -1;
        private volatile io.deephaven.engine.table.impl.locations.TableDataException failure;

        Location(TableKey tk, TableLocationKey key, Source src) {
            super(tk, key, true);
            this.src = src;
        }

        /** grows the location to {@code size} rows (call on the receiving thread; no executor hop) */
        synchronized void publish(long size) {
            if (size > published) {
                published = size;
                handleUpdate(RowSetFactory.flat(size), System.currentTimeMillis());
            }
        }

        /**
         * the table can never grow again: listeners (the Deephaven table) get the failure now, a table that
         * subscribes later (first use after the failure) gets it when it activates
         */
        void fail(Exception cause) {
            failure = new io.deephaven.engine.table.impl.locations.TableDataException(cause.getMessage(), cause);
            activationFailed(TOKEN, failure);
        }

        @Override
        protected ColumnLocation makeColumnLocation(String name) {
            return new Column(this, name, src);
        }

        @Override
        public void refresh() {
            publish(src.size());
        }

        @Override
        public List<io.deephaven.api.SortColumn> getSortedColumns() {
            return List.of();
        }

        @Override
        public List<String[]> getDataIndexColumns() {
            return List.of();
        }

        @Override
        public boolean hasDataIndex(String... columns) {
            return false;
        }

        @Override
        public BasicDataIndex loadDataIndex(String... columns) {
            return null;
        }

        @Override
        protected void activateUnderlyingDataSource() {
            var f = failure;
            if (f != null) {
                activationFailed(TOKEN, f);
                return;
            }
            publish(src.size());
            activationSuccessful(TOKEN);
        }

        @Override
        protected void deactivateUnderlyingDataSource() {
        }

        @Override
        protected <T> boolean matchSubscriptionToken(T token) {
            return token == TOKEN;
        }

        @Override
        public String getImplementationName() {
            return "QuestDbTdsLocation";
        }
    }

    static final class Column extends AbstractColumnLocation {
        private final Source src;
        private final int col;

        Column(TableLocation loc, String name, Source src) {
            super(loc, name);
            this.src = src;
            Integer c = src.layout().index.get(name);
            this.col = c == null ? -1 : c;
        }

        @Override
        public boolean exists() {
            return col >= 0;
        }

        private <A extends Any> AppendOnlyRegionAccessor<A> accessor() {
            return new AppendOnlyRegionAccessor<A>() {
                @Override
                @SuppressWarnings("unchecked")
                public void readChunkPage(long firstRowPosition, int minimumSize, WritableChunk<A> dst) {
                    try {
                        src.read(firstRowPosition, col, (WritableChunk<Values>) (WritableChunk<?>) dst);
                    } catch (RuntimeException e) {
                        throw e;
                    } catch (Exception e) {
                        throw new io.deephaven.engine.table.impl.locations.TableDataException(
                                "QuestDB TDS read of " + getName() + " at " + firstRowPosition + " failed", e);
                    }
                }

                @Override
                public long size() {
                    return src.size();
                }
            };
        }

        @Override
        public ColumnRegionChar<Values> makeColumnRegionChar(ColumnDefinition<?> d) {
            return new AppendOnlyFixedSizePageRegionChar<>(MASK, src.pageSize(), accessor());
        }

        @Override
        public ColumnRegionByte<Values> makeColumnRegionByte(ColumnDefinition<?> d) {
            return new AppendOnlyFixedSizePageRegionByte<>(MASK, src.pageSize(), accessor());
        }

        @Override
        public ColumnRegionShort<Values> makeColumnRegionShort(ColumnDefinition<?> d) {
            return new AppendOnlyFixedSizePageRegionShort<>(MASK, src.pageSize(), accessor());
        }

        @Override
        public ColumnRegionInt<Values> makeColumnRegionInt(ColumnDefinition<?> d) {
            return new AppendOnlyFixedSizePageRegionInt<>(MASK, src.pageSize(), accessor());
        }

        @Override
        public ColumnRegionLong<Values> makeColumnRegionLong(ColumnDefinition<?> d) {
            return new AppendOnlyFixedSizePageRegionLong<>(MASK, src.pageSize(), accessor());
        }

        @Override
        public ColumnRegionFloat<Values> makeColumnRegionFloat(ColumnDefinition<?> d) {
            return new AppendOnlyFixedSizePageRegionFloat<>(MASK, src.pageSize(), accessor());
        }

        @Override
        public ColumnRegionDouble<Values> makeColumnRegionDouble(ColumnDefinition<?> d) {
            return new AppendOnlyFixedSizePageRegionDouble<>(MASK, src.pageSize(), accessor());
        }

        @Override
        public <T> ColumnRegionObject<T, Values> makeColumnRegionObject(ColumnDefinition<T> d) {
            return new AppendOnlyFixedSizePageRegionObject<>(MASK, src.pageSize(), accessor());
        }
    }
}
