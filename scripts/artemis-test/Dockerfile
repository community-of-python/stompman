FROM apache/activemq-artemis:2.37.0-alpine AS artemis

FROM eclipse-temurin:17-jdk AS compiler
COPY --from=artemis /opt/activemq-artemis/lib /artemis-lib
COPY DropSendReceipt.java /src/
RUN javac -cp '/artemis-lib/*' -d /classes /src/DropSendReceipt.java \
    && jar --create --file /drop-send-receipt.jar -C /classes .

FROM artemis
COPY --from=compiler /drop-send-receipt.jar /opt/activemq-artemis/lib/
RUN /opt/activemq-artemis/bin/artemis create --silent --require-login --user unused --password unused /tmp/broker \
    && mkdir etc-override \
    && sed '/<acceptors>/i\      <remoting-incoming-interceptors><class-name>stompman.testing.DropSendReceipt</class-name></remoting-incoming-interceptors>\n      <remoting-outgoing-interceptors><class-name>stompman.testing.DropSendReceipt</class-name></remoting-outgoing-interceptors>' \
       /tmp/broker/etc/broker.xml > etc-override/broker.xml \
    && rm -rf /tmp/broker
