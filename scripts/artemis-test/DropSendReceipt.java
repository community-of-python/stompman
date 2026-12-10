package stompman.testing;

import java.util.Set;
import java.util.concurrent.ConcurrentHashMap;

import org.apache.activemq.artemis.core.protocol.stomp.StompFrame;
import org.apache.activemq.artemis.core.protocol.stomp.StompFrameInterceptor;
import org.apache.activemq.artemis.spi.core.protocol.RemotingConnection;

public final class DropSendReceipt implements StompFrameInterceptor {
    private record Receipt(Object connectionId, String receiptId) {}

    private static final Set<Receipt> pendingDrops = ConcurrentHashMap.newKeySet();

    @Override
    public boolean intercept(StompFrame frame, RemotingConnection connection) {
        if ("SEND".equals(frame.getCommand()) && "true".equals(frame.getHeader("test-drop-stomp-receipt"))) {
            String receiptId = frame.getHeader("receipt");
            if (receiptId != null) {
                pendingDrops.add(new Receipt(connection.getID(), receiptId));
            }
        }
        if ("RECEIPT".equals(frame.getCommand())) {
            return !pendingDrops.remove(new Receipt(connection.getID(), frame.getHeader("receipt-id")));
        }
        return true;
    }
}
