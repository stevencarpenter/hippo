"""Evaluate arithmetic text."""


def tokenize(text):
    """Return the tokens of text: ints and the one-character operators and parentheses."""
    tokens = []
    position = 0
    while position < len(text):
        character = text[position]
        if character == " ":
            position += 1
        elif character.isdigit():
            end = position
            while end < len(text) and text[end].isdigit():
                end += 1
            tokens.append(int(text[position:end]))
            position = end
        elif character in "+-*/()":
            tokens.append(character)
            position += 1
        else:
            raise ValueError("unexpected character: " + repr(character))
    return tokens


class _Parser:
    def __init__(self, tokens):
        self.tokens = tokens
        self.position = 0

    def peek(self):
        if self.position < len(self.tokens):
            return self.tokens[self.position]
        return None

    def take(self):
        token = self.peek()
        if token is None:
            raise ValueError("unexpected end of text")
        self.position += 1
        return token

    def expression(self):
        value = self.term()
        while self.peek() in ("+", "-"):
            if self.take() == "+":
                value = value + self.term()
            else:
                value = value - self.term()
        return value

    def term(self):
        value = self.factor()
        while self.peek() in ("*", "/"):
            if self.take() == "*":
                value = value * self.factor()
            else:
                value = value / self.factor()
        return value

    def factor(self):
        token = self.take()
        if token == "(":
            value = self.expression()
            if self.take() != ")":
                raise ValueError("expected )")
            return value
        if isinstance(token, int):
            return token
        raise ValueError("unexpected token: " + repr(token))


def evaluate(text):
    """Return the value of the arithmetic text. Invalid text raises ValueError."""
    parser = _Parser(tokenize(text))
    value = parser.expression()
    if parser.peek() is not None:
        raise ValueError("unexpected token: " + repr(parser.peek()))
    return value
